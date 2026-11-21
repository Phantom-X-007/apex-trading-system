# stack_core: causality, live risk and research-to-live parity (2026-11-20)

Scope: the live book, runner `stack_core` (HL_EDGE 109 and its 06:00 amendment). It runs in three places:
- the paper runner and the testnet copy, both with the carry at `stack_exec.CORE_CARRY_MULT` 5.0 and `LIMITS_MAX` (6x gross, 1.25 a coin, 6x turnover, flat at a 25 % drawdown or an 8 % day);
- the mainnet pilot, unarmed: `mainnet.run_kwargs({"runner": "stack_core"})`, carry at `MAINNET_CORE_CARRY_MULT` 3.0, `RiskLimits(2.0, 0.05, 4.0, 48 h)`, flat at 10 % / 3 %.

Neither has the HYPE hedge (`hedge=False`). Tests: `tests/test_live_causality.py` (27 tests, synthetic data, no network). Severity: **H** can change live risk or the book materially, **M** changes PnL or behaviour measurably, **L** is cosmetic or bounded.

## 1. Decomposition

Notation: `t` is a UTC time and `D` a daily bar label (bar D runs from D 00:00 to D+1 00:00). A 4-hour bar labelled `L` closes at `L+4h`, and a 1-hour bar labelled `h` closes at `h+1h`. Weights are fractions of book equity `E`.

### 1.1 Carry targets: hl_shadow.run, which writes `state/fund/hl_shadow/hl_core_targets.json`

The writer is `apex/fund/hl_shadow.run`. fund_tick's `hl_books` step calls it when `hl_shadow.due()`, that is, 20 h after its last run. It runs after the limit steps and before `estate` and the stack passes. The runner reads the file through `hl_core_exec.read_targets(hx.TARGETS)`.

- **Data.** `refresh_carry(now)` builds the panels:
  - P is the HL daily close and V is close × base volume. Only closed days are kept (`index < now.floor("D")`), cached in `data/hl/live/d1`.
  - F is the HL hourly funding summed per day. A day counts only with all 24 settlements (`funding_daily`).
  - Binance premiumIndexKlines 1-hour files, cached in `data/hl/live/premium`. Each day's file appears about a day later.
- **Signal.** `B_D = 3·mean_D(p̄ + clip(1e-4 − p̄, ±5e-4))`, where `p̄` is the 8-hour rolling premium (`rebuild_funding`). Then `s_D = −Σ_{k=1..7} B_{D−k}`: a rolling 7-day sum with at least 5 days, shifted 1, so the as-of day's own premium file is never read. The signal is masked to `carry_universes` (top 65 by 30-day ADV, frozen per day in `carry_universes/D.json`).
- **Weights** (`carry_weights`):
  - `elig` = top 50 by 30-day ADV with ADV ≥ $0.5M on candle volume. This is the registered equivalent of research's $1M on the bulk stats, which count about 1.9× the candle volume (HL_EDGE line 136).
  - `b = balanced(s·elig)`: ±1 on the top and bottom thirds, with at least 15 names.
  - `σ_D` = 30-day std of log returns (at least 10 days). `w = b/σ`, normalised so that `Σ|w|σ = RISK_UNIT`.
  - Set on **Mondays** and carried forward (ffill). A coin with no price that day gets 0 (`delist_mask(P, True)`).
- **Scale.** `k_D = 0.10 / (√365 · std_{90d}(net_{<D}))`, capped at 25. Until there are 30 live days from 2026-11-05 it is 3.46 (`sleeve_scale`, shifted 1). The value used is the one for the coming day.
- **File.**
  - `perps_c = round(0.5 · k · w_{c,D*}, 5)`, where D* is the last closed day.
  - `as_of = D*`.
  - `spot_HYPE = 1/3` if `carry_positions(HYPE funding)` is on. It is ignored here, as there is no hedge.
- **Scored record (PnL).** `net_D = Σ w_{D−1}·r_D − Σ w_{D−1}·F_D − Σ|Δw_D|·(4.5 + 2 or 6) bp` (`carry_score`). A coin whose data stops is closed on the first day without it, plus 6 bp. A held, listed coin with no newest price **raises**, so the day and the file are held back.
- **Timing.** The decision is at D* close = D*+1 00:00. The file is written at hl_shadow's run, 0-20 h later. Data latency: the premium is 1 day late by construction, and funding settles hourly.

### 1.2 Carry multiplier and drawdown throttle: stack_exec `_core_carry`, `dynamic.throttle`

- **Multiplier.** `m = K · max(0, 1 − dd/0.25)`. K is 5.0 on paper and testnet, and 3.0 on mainnet.
- **Drawdown.** `dd = 1 − E_now/peak`, with `peak` taken from `<book>/risk.json`. Every watch (hourly, and every 5 minutes in the fast watch) sets `peak = max(peak, E)` (`hx.check_halt`).
- **Which equity.** `E_now` is the pass's own equity when the hook belongs to the same book (`_carry_kw`, `dynamic._same_book`). Otherwise it is the book journal's last `equity` line.
- **Applied to the targets.** The carry perps become `2 · perps · m` (`stack_targets`). Per coin that is `K·throttle·k·w_c`.
- **Who uses which.** The paper pass uses its own equity. The testnet copy (state `stack_core/testnet`) reads the **paper** book's risk.json and journal. Mainnet reads `state/mainnet/book`.

### 1.3 bayes_band at 0.25: `_core_extras` → `estate_shadow.bayes_band_extras` → `bayes_v2.positions(…, "band_vt", n, "4h")`

- **Data.** `data/live_estate/<coin>_1h.parquet` holds HL 1-hour candles labelled by their open. `estate_shadow.refresh_hours` writes them with only closed bars, de-duplicated (last write kept) and sorted. fund_tick's `estate` step runs before the stack passes, under a read budget.
- **Read.** `closed_hours(raw, now)`, new in this audit, keeps bars with `h+1h ≤ now`, sorted with the last duplicate kept. A coin is stale, and so held as cash, if its last bar closed more than 3 h before now. `complete_4h` then keeps only hours in closed 4-hour bins.
- **Posterior.** `posterior` is the source's eight MA votes (EMA, SMA, DEMA and VWMA at n and n−n/3) on typical price, combined Bayes-style; NaN becomes 0.5.
- **Position.**
  - `band_position`: long above 0.6 until under 0.5, short below 0.4 until over 0.5.
  - × `vol_weight` = `min(2, 0.40 / (σ_30d · √(365·6)))`.
  - `sticky`: re-sized only on a side flip or more than 25 % drift.
- **Weight.** `w_coin = Σ_{n∈{30,60,120}} (0.25/3/20) · pos_n(L*)`, where L* is the last closed 4-hour bin. This gives at most 0.025 a coin and 0.5 gross.
- **PnL (research, `continuous_daily`).** The weight decided at close i is held from open i+1: `Σ held·(o_{i+1}/o_i − 1) − |Δheld|·4.5 bp − held·funding at each settlement`. Positive funding is paid by longs.

### 1.4 The weekend fade: `fade_targets`, `x.fade_from_prices`, `x.load`

- **Data and window.**
  - `x.load(now)` reads `data/hl/xyz/{d1,h4,funding}` and `universe.json`, written by `xyz_shadow.refresh` (fund_tick's `hl_xyz` step, after the stack passes). It keeps d1 bars with `D+1d ≤ now`, h4 bars with `L+4h ≤ now` and settlements `≤ now`.
  - Sunday is `s`. Entry is allowed in `[s+20h, s+22h)` and the legs are held for `[s+20h, s+28h)`.
- **Signal at entry.**
  - `move_c = ln(mid_c(now) / C_c(s−28h))`, measured from the close at Sat 00:00 to the live mid.
  - A market is eligible if its 30-day median USD volume at Friday is at least $1M, its Friday daily vol is above 0, and `|move| ≥ 1 %`.
  - Mids that are bad, or more than 20 % from the last closed 4-hour bar, are dropped (`sanitize_mids`).
- **Sizing.**
  - `w_c = −sign(move_c) · (1/σ_c) / Σ(1/σ)`, with gross 1.
  - × `k = min(1, 0.04 / (0.15 · gross)) = 0.267`, so a 15 % move against every leg loses at most 4 %.
  - Then the net caps (1.6) apply, and the size is fixed in `fade_legs.json` (`fix_fade`) until the exit at the first pass from Mon 04:00.
- **Emergency exit.** A leg paying funding of at least 1 %/h is closed.
- **PnL (research, `weekend_fade`).** `Σ w·[side·(C(s+24h)/C(s+16h) − 1) − side·Σfunding(s+20h, s+28h] − (2·fee + 3·slip)]`, with fee 0.9 bp in growth mode and slip of 1, 3 or 8 bp by volume rank.

### 1.5 RiskLimits clipping: `desk/risk.review`

- **Clip.** `w_c ← sign·min(|w_c|, max_coin)`. A non-finite target holds the current position. A held coin with no target goes to 0.
- **Scale.** If `G = Σ|w| > max_gross`, every w is multiplied by `max_gross/G`.
- **Hold the whole cycle** if turnover `Σ|w − cur| > max_turnover`, if the data is older than 48 h, or if its age is below 0 (`age = now − (as_of + 1d)`).

### 1.6 Margin fit and net caps

- **Net caps** (`net_caps`). For each of crypto and xyz, the extras and the fade are scaled by k ∈ [0, 1] so that `|Σw| ≤ 0.10`. A fade fixed at entry is counted but not cut. The carry is not net-capped.
- **Margin fit** (`fit_margin`). It returns at once when `spot_HYPE ≤ 0`, so for stack_core it is a **no-op** (tested). What actually bounds margin is RiskLimits, the order gate (0.40 of equity an order), the testnet venue's `REAL_MARGIN_MAX` 0.80 and per-coin leverage caps, and on mainnet the venue's `MARGIN_MAX` 0.80 opening check.

## 2. Adversarial audit (top ways each part fails)

| Part | Leak future data | Blow up live risk | Misstate PnL |
|---|---|---|---|
| Carry file | (a) The premium of the as-of day would leak without the `shift(1)`: guarded and tested. (b) Research `xs_book` closes delisted coins with hindsight (`P.shift(-1)`): research-only and slightly optimistic. Forward uses `delist_exit`. (c) The rolling 7-day sum counts rows, not days: a missing P day stretches the window. L | (a) **H:** at 5x, any leg whose stack weight `10·perps_c` exceeds 0.40 (file weight above 0.04) is **removed whole** by the order gate (`MAX_ORDER_EQUITY`), so the book opens without its largest, lowest-vol legs and becomes directional. Reproduced in the E2E harness (BTC at 0.50 was blocked). (b) A missing newest candle for a held coin holds the file back: after 48 h the Risk Officer holds the whole book, including bayes_band and fade entries. (c) At mainnet's 5 % coin cap the inverse-vol shape is clipped toward equal-weight ±5 % legs (**Audit S17 correction, 2026-11-21:** this makes the pilot *more* dollar-balanced, not less — see S17 note below). | (a) The paper venue charges a flat 6.5 bp, against research's 10.5 bp on coins outside the top 10. (b) At 5x the blocked legs mean the paper record is not the 5x rule. |
| Multiplier / throttle | (a) The throttle reads "latest state", not state at `now`. It is causal live (single writer, written before read) but not replayable. L | (a) The **testnet copy** is throttled by the **paper** book's journal equity, which can be a cycle up to about 20 h old (decision D6), so the lever can be over- or under-throttled. (b) On an unreadable risk.json the throttle returns 1.0 (the full 5x), but the watch's sticky trip flattens first. (c) 5x × the testnet gear (up to 5, `state/testnet/gear.txt`) gives real legs up to 25× the 1x unit, while RiskLimits only see ungeared units. | Live drawdown is measured against intraday peaks of the whole stack_core book. Research (`turbo_score`) uses the prior day's close-to-close drawdown of the half-carry, half-hype book. |
| bayes_band | **Found and fixed:** bars that closed after `now` changed the weight (a refresh landing mid-pass, or a replay), and an unsorted file read as stale. (b) The volume seam: old rows with NaN volume are filled with 1.0 beside real volumes, so a VWMA window spanning the seam is distorted. Unverified on the PC; see 5. | (a) If every coin is stale for more than 3 h (the estate refresh is down), the sleeve's weights go to 0 and it is **closed** and reopened later, paying the costs. (b) At most 0.025 a coin: small. | Delayed trades: `sleeves_moved` needs a 1 % move, a flip, or an entry or exit of at least 0.3 %, while one length on one coin is `0.0042·vt` (≤ 0.0083). Same-side changes wait for the 20-hour schedule. The Executioner band (0.3 % of E) drops single-length changes when vt < 0.72. |
| Fade | (a) Research fills at the same 4-hour close that measures the move. Live measures and fills at the mid. Measured on research's side: the `stale_info` variant. (b) `x.load` filters by now: tested. | (a) **Found and fixed:** a repeated bar time in a d1 or h4 file raised in `x.load`. Inside the window that made the pass a fault, held with reductions only. (b) Isolated builder margin: a leg is wiped by a move of about 17 % at 3x (HL_EDGE 37). (c) A missed 20-22 h entry means no fade that weekend. | The paper venue charges 6.5 bp a side, against research's 1.8 + 3·slip per round trip: an overstatement for the top 30 markets and an understatement for the rest. Survivors only (HL_EDGE section 11). |
| RiskLimits | None (pure) | (a) The turnover check is **all or nothing**. On the testnet `max_turnover` = `max_gross` = 6, so a rebalance moving more than half of a 6x book holds **every** order, exits included, hourly until the targets shrink. On mainnet 4 = 2×2, which cannot bind between two capped books. (b) A NaN target holds the old position instead of closing it. | Clipping changes the scored book. |
| Net caps / margin | None | (a) A NaN weight sets its group's scale to 0 (fail safe, tested). (b) The carry's own net exposure is never capped, only bounded by gross. (c) The margin fit is a no-op without the hedge. | bayes_band is long-biased (cluster 236). At net above 0.10 it is cut, so live holds less than the 0.25 scored. |

> **Correction note (Audit S17, 2026-11-21 — per `docs/audit/parts/strategies.md` S01/S17):** Table 2 carry row (c) originally stated that clipping the inverse-vol shape at mainnet's 5 % per-coin cap makes the book "no longer dollar-balanced". That sign is backwards: the unclipped inverse-vol book is dollar-imbalanced (lower-vol legs dominate), whereas `carry_weights` selects equal counts of long and short coins (top/bottom thirds) and the 5 % per-coin cap clips 27 of 32 legs at 3x into an almost equal-weight ±5 % book, moving net dollar exposure closer to zero rather than away from it (2026-11-20 snapshot at 3x: pre-clip gross 2.503, net -0.275 -> post-clip gross 1.532, long +0.765 / short -0.767, net **-0.003**, with the 2x gross cap not binding). The 5 % per-coin cap makes the pilot **more** dollar-balanced, not less — while changing the strategy's weighting shape from inverse-vol to near-equal-weight (S01).

## 3. Lookahead shuffling test: what it covers (tests/test_live_causality.py)

The method is the same for every target or weight producer, through its real code. Every input after t is changed and later rows are added (prices, volume, funding, Binance premium, files on disk). The output at or before t must be bit-identical (exact repr, or int64 views of the floats).

- **Carry:**
  - `carry_weights` at 4 cut points, with a coin delisted and a coin listed after t;
  - `sleeve_scale` and the coming day's scale;
  - **`hl_shadow.run` end to end** through `refresh_carry`, with a fake HL info API and a fake Binance archive (zip CSV). Today's bars and funding, and the as-of day's own premium file, are mutated. Both `hl_core_targets.json` and `carry_daily.parquet` are identical;
  - repeated and unsorted venue rows give an identical file;
  - a delisted, a 7-day-old, a zero-volume and a gappy coin cause no crash, and none of the first three is in the book;
  - a held, listed coin's missing newest candle raises and leaves the file untouched.
- **bayes_band:**
  - `bayes_band_book` for every length at 3 cut points;
  - `bayes_band_extras` with bars on disk 40 min, 4 h and 5 days past now (**failed before the fix**);
  - unsorted and repeated files (**failed before**);
  - NaN prices, missing hours, zero volume, a delisted coin, a coin listed 12 days ago, and all coins stale.
- **Fade:**
  - `fade_targets` and `fade_legs.json` at entry, with future bars and settlements;
  - legs held to the exit;
  - repeated and unsorted files (**raised before the fix**);
  - delisted, zero-volume and new markets left out;
  - a NaN mid and a 60 % jump left out and named;
  - the stress bound.
- **Throttle:** a later journal line changes nothing given the pass's equity. The testnet path reads the journal, and that is documented.
- **RiskLimits:** both limit sets, the clip and scale bounds, NaN, turnover hold and a future-dated file.
- **Net caps and margin fit:** the bounds, the fixed fade, NaN fail-safe, and the no-op without a hedge.
- **The whole pass:**
  - `stack_exec.run(**runner_args("stack_core"))` at Sunday 20:10 and Tuesday 09:20, and `mainnet.run_kwargs` stack_core at the entry. World A ends at t; world B has every later bar and settlement changed. The orders, records, venue state and fade file are identical. The throttle is seen acting (4.00x and 2.40x).
  - The mainnet book holds at most 5 % a coin and 2x gross.
  - A targets file dated after now is never traded.

**Fixes made (both minimal; a no-op on clean input):**

1. `estate_shadow.closed_hours`, used by `bayes_band_extras`, keeps only bars closed by `now`, sorted, with the last duplicate kept, as the writer does.
2. `hl_xyz.load` keeps the last of a repeated bar time in d1 and h4, as it already did for funding and as `xyz_shadow._merge` writes.

The same unfiltered pattern remains in `chassis_extras`, `lab_positions` and the superatr readers. Those are not in stack_core and are left unchanged.

## 4. Research-to-live parity

| # | Part | Discrepancy | Quantified | Sev | Kind |
|---|---|---|---|---|---|
| P1 | Carry size | HL_EDGE 109 calls 3x "cluster 54's core_turbo_30 level", but core_turbo_30 holds the 30 %-vol carry on **half** of capital (`0.5·3·k·w = 1.5·k·w`). stack_core puts `K·k·w` on the whole of it. | Carry exposure is **2.0×** the evidence on mainnet and **3.33×** on the testnet and paper, with no hype half beside it. | H | decision D1 |
| P2 | Owner's mix | The scoreboard figure of +7.59 % summed `core_turbo_30 + weekend_fade + 0.25·bayes_band`. Live holds the fade at a gross of 0.267 or less (stress-scaled), with net xyz capped at 0.10 and only cross builder markets on mainnet. bayes_band is net-capped at 0.10. | The fade is 10-27 % of the size scored. bayes_band is cut whenever its net exceeds 0.10: at all-long with vt≈1 (net 0.25) it keeps 40 %. | H | D2 |
| P3 | Carry at 5x | The order gate's 0.40-of-equity-an-order cap removes any leg above 0.40 whole. | It binds when a file weight exceeds 0.04 (5x) or 0.067 (3x). Mainnet's 5 % clip prevents it there. | H | D3 |
| P4 | Carry fill timing | Research fills at the next daily close. Live, the file is written 0-20 h after the Monday close, and the runner trades on its own 20-hour schedule, with no trigger on a new file. | 0-40 h late, about 20 h on average. The registered attack "one day late" scored *better* (Sharpe 2.73 against 2.37), so this is not a known cost. | M | D4 |
| P5 | Throttle | Live uses the current equity against intraday peaks of the whole stack_core book. Research uses the prior day's close drawdown of the turbo book, half of it HYPE carry. | Live cuts earlier and deeper: a 2 % intraday spike that reverses counts as 2 % drawdown live and 0 in research. | M | D5 |
| P6 | Testnet throttle | The paper book's journal equity (last cycle) is set against the paper book's current peak. | A paper book at a new high since its last cycle reads as down: the lever is `5·(1 − x/0.25)` for a stale gap x (2 % gives 4.6x). | M | D6 |
| P7 | bayes_band data | Research uses Binance 1-hour bars and funding. Live uses HL 1-hour bars and funding. | Cluster 236: signs agree 98.3 %, weight correlation 0.986, daily return correlation 0.998. | L | registered |
| P8 | bayes_band fills | Research fills at the next 4-hour open, for every change. Live trades about 20-25 min after the close, but only past the `sleeves_moved` thresholds and the Executioner band. | Same-side per-length changes (≤ 0.0083) wait up to 20 h. Cluster 236: a one-bar delay costs 0.06-0.08 Sharpe, and a 5-bar wait is not measured. | M | D7 |
| P9 | bayes_band warm-up | `band_position` and `sticky` depend on the path from the file's first bar (about 200 days before the first fetch). Research starts at the period's start, or warms 3 months for 2026. | EMA seed weight after 200 days at span 120 (4 h) is about 2e-9. Hysteresis memory lasts until the next flip. A torn file is re-fetched from now − 200 d and can flip a held position once. | L | note |
| P10 | Carry universe | Research uses bulk-stats volume with a $1M floor. Live uses candle volume with a $0.5M floor and the frozen top-65 list. | This is the registered equivalence (×1.9). Top 50 sits inside top 65, so the list itself is identical. | L | registered |
| P11 | Survivorship | The carry research Binance funding set is survivorship-free. HL builder markets in the fade research are survivors only. The 20 bayes_band coins were picked in 2026. | Unknown size (HL_EDGE section 11). | M | note |
| P12 | Cost model | Paper `stack_core` is a flat 6.5 bp a side. Research charges carry 6.5 / 10.5, bayes_band 4.5, and the fade 1.8 + 3·slip a round trip. The testnet shadow uses `tiered_cost_bp`. | Carry outside the top 10 is understated by 4 bp a side. The fade is overstated for the top 30 markets (13 against 4.8-10.8 bp) and understated for the rest (25.8). | M | owner's call already recorded in execution.py |
| P13 | Funding | Signal: Binance in its 8-hour form for every coin. Charges: HL hourly for both. The sign convention is the same (longs pay positive). | The rebuild tracks 0.90-0.99 on 8-hour coins and 0.72-0.85 on 4-hour coins (registered). | L | registered |
| P14 | Rounding | Research uses continuous weights. Live has lot and tick rounding, a band of 0.3 % of E, a $10 minimum, 5-decimal fade rounding, and slices on real venues. | At $5k mainnet, legs under $15 are not traded. | L | design |
| P15 | Vol-scale warm-up | `sleeve_scale` is the constant 3.46 until 30 live days (2026-12-05). | Registered. | L | registered |

No discrepancy was a clear mistake against a registered rule, so no parity fix was made. P1 is a documentation error in HL_EDGE 109, which agents may not edit; the code matches the registered text.

## 5. Decisions for the owner (nothing here changes until he says so)

- **D1.** Is stack_core's "3x" meant to be core_turbo_30's carry exposure? Matching it would mean a multiplier of 1.5 on mainnet. The 5x testnet book has no evidence at any level ("No forward record exists at 5x").
- **D2.** Accept that the live fade and bayes_band are a fraction of what the scoreboard summed, or re-score the mix as it is actually held (fade at 0.267 and the net caps).
- **D3.** At 5x, either raise or slice the order gate's 0.40 cap for the carry, or cap the multiplier so that no leg passes 0.40. Today the largest legs are silently missing.
- **D4.** Trigger a carry trade when a new `as_of` arrives, or keep the 20-hour schedule.
- **D5 and D6.** Measure the throttle on daily closes as registered, and/or pass the paper book's current equity (or the testnet's own) to the testnet copy's throttle.
- **D7.** Lower `SLEEVE_DRIFT` for bayes_band, or accept the delays.
- **D8.** On the testnet, set `max_turnover` above `max_gross`, or let reductions through a turnover hold.
- **D9.** The testnet gear compounds with the 5x: confirm the intended real exposure.

**Unverified (needs the PC's data):**
- the real `hl_core_targets.json` largest weight (for P3);
- whether any `data/live_estate/*_1h.parquet` still has NaN volume rows within the last 20 days (for the seam in 2b);
- `state/testnet/gear.txt`;
- the actual size of the delays in P4 and P8.

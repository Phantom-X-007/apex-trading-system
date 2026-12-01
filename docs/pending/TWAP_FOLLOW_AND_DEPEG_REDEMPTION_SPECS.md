# Pre-Registration Drafts (Track A #3): `TWAP-Follow` and `Depeg-With-Redemption`

- **Wave 43-B, pure Lane A, documentation only.** Closes `docs/APEX_MASTER_STRATEGY.md` section 15, Track A item 3 ("TWAP-follow and depeg-with-redemption registrations (I2)").
- **Not registered.** These are drafts. `docs/HL_EDGE.md` and `apex/trials.py` (`REGISTRY_TRIALS = 320`) are untouched; the main agent merges a registration and raises the count only after reading this. No real-data run, holdout, order or deployment is authorised by this file.
- **Builds on:** `docs/pending/strat_twap_metaorder.md` (the earlier TWAP draft), `docs/pending/flow_calendar_and_twap_h9_h13.md` sections 2, 3, 6 and 7 (the pure scorers), `docs/pending/STRAT_PEG_AND_YIELD_ARB.md` (peg mathematics), and the implementation in `apex/flow_calendar_desk.py` (`evaluate_twap_follow`, `evaluate_coupling4_weekend_fade_twap_veto`, `evaluate_depeg_redemption`, `flow_calendar_prefix_sha256`).
- **Governing rules:** `docs/GROUND_TRUTH.md` sections 0, 1.1, 2, 5 and 6 (register first; holdouts open once; no fills at the mid; causal integrity; `prefix_sha256`), and Hard Lines 1 to 5 in `docs/APEX_MASTER_STRATEGY.md`.

## 0. How to read this file

| Tag | Meaning |
|---|---|
| **Pinned** | A constant that exists in code today; the spec reuses it unchanged. |
| **Chosen** | A registration choice made here; it is fixed before any result is seen and is the thing the main agent reviews. |
| **Gap** | Something the spec needs that the code does not yet have. Listed in section 4. |

Each registration is **one cluster and one trial** (`docs/HL_EDGE.md` convention). Variants are read under the same registration before any holdout is opened, never as new trials to shop for a pass.

## 1. `TWAP-Follow` (also carries `C04`, and shares its harness with `H10` and `H11`)

### 1.1 Mechanism and counterparty

Hyperliquid publishes on-chain TWAP orders. A TWAP slicer executes mechanical, fixed-size child orders about every 30 s regardless of temporary price impact, so while one is working there is persistent, predictable, one-sided pressure for its remaining duration. The counterparty is the slicer's owner, who has chosen to trade slowly and to accept the impact. We follow the order only for its remaining life and never lead it. Master Strategy section 7, I2 "Dark pools" row: "a big TWAP is working, so trade with it for its remaining duration, registered."

**Relation of the three labels.**

| Label | What it is here |
|---|---|
| `TWAP-Follow` (this section) | The traded leg: ride a verified active TWAP to its end. The single registered cluster. |
| `C04` (`C04_TWAP_X_FADE_VETO`) | A veto-only coupling that consumes the same TWAP state: never fade a weekend move into a working TWAP on the same coin. No P&L of its own; evaluated as an A/B on the fade (section 1.8). |
| `H10`, `H11` | Sibling announced-flow legs (CEX spot delisting; index and ETF rebalance) with the same mechanical-counterparty logic. They share the harness below (causal windows, costs, vetoes, prefix proof) but are separate registrations with their own event definitions (`flow_calendar_and_twap_h9_h13.md` sections 2 and 3; `H10` is registered apart from the failed futures-delist study, HL_EDGE 140). Section 1.9 gives only what the shared harness needs. |

### 1.2 Causal windowing

All times are exchange or receipt milliseconds, never PC time (`docs/GROUND_TRUTH.md` section 0.2).

- A TWAP declaration is **visible** at `v = recv_ms + 5,000` (`TWAP_DEFAULT_VISIBILITY_DELAY_MS`, pinned). Before `v` it does not exist for any decision, filter or veto.
- Decisions run on a 30 s grid. The first decision for a TWAP is the first grid point at or after `v`. One entry per TWAP.
- State used at decision time `t` must be the state **as known at `t`**: status, executed notional and remaining notional are rebuilt from the recorded child-fill log with receipt time at or before `t`. Reading a TWAP's final `status` or final `remaining_notional_usd` for an event replayed in the past is lookahead (see gap G1).
- `ADV24h(t)` is the trailing 24 h USD volume ending at or before `t`.
- Market data used for entry and exit is the first quote with receipt time at or after the decision plus modelled latency (`130 ms` PC, `10 ms` Tokyo). A quote older than the freshness limit (5 s in the earlier draft) is not a quote.

### 1.3 Signal math

For a declaration with side `d` (`+1` buy, `-1` sell), total notional `N`, start `s`, end `e`:

```
R_t   = max(0, e - t) / 60,000                          remaining minutes
M_t   = N - executed_notional_known_at(t)               remaining notional, USD
rho_t = M_t / ADV24h(t)                                  remaining share of daily volume
lam_t = M_t / R_t                                        remaining slice rate, USD per minute
```

**Entry gate (all required; every failed gate is recorded as a reason code, none is silently dropped):**

| Gate | Value | Source |
|---|---|---|
| Declaration matched to an on-chain TWAP action, status `ACTIVE`, `t < e` | required | Pinned (`verified_onchain`, `status`) |
| Remaining duration `R_t` | `>= 15` min | Pinned (`TWAP_DEFAULT_MIN_REMAINING_MIN`) |
| Remaining share `rho_t` | `>= 0.005` (0.5% of ADV) | Pinned (`TWAP_DEFAULT_MIN_ADV_SHARE`) |
| Contra-side depth within 10 bp of mid | `>= $25,000` | Pinned floor; the 10 bp window is **Chosen** |
| Net modelled edge after maker round trip | `> 0` | Pinned (`TWAP_FOLLOW_EDGE_BELOW_COSTS`) |
| Our order | `min(desired, 10% of depth, 20% of M_t)`, at least $10 | Pinned (`approved_size`, `$10` minimum order, `docs/GROUND_TRUTH.md` section 1.1) |

The code's gross-drift prior `min(150 bp, rho_t x 2200)` is a **gating heuristic only**. The registered statistic is the realised net return of the traded event, never that model.

**Direction and exit.** Trade in `d`. Exit at `e` (the TWAP's scheduled end) using the same crossing rule as entry. Exit earlier on: the TWAP leaves `ACTIVE` (cancelled or expired), the hard stop, or a veto trigger firing after entry.

**Hard stop (Chosen):** `4 x ATR(20)` of 1-hour bars at entry, capped at 25% of entry price, matching the stop used elsewhere in the stack. A stop is a risk reduction and is never blocked.

**Realised net return of one event, in bp:**

```
r_net = d * (P_exit - P_entry) / P_entry * 10,000
        - cost_mult * (fee_entry + fee_exit + slip_entry + slip_exit)
        - d * funding_hourly * hold_hours * 10,000
```

`P_entry` is the ask for a buy and the bid for a sell at the first fresh quote after the latency; `P_exit` the opposite side. No mid fills.

### 1.4 Cost model (`docs/GROUND_TRUTH.md` section 1.1)

| Item | Value | Note |
|---|---|---|
| Taker fee, HL native perps | 4.5 bp per side | base tier; the repo marks it unverified |
| Maker fee, HL native perps | 1.5 bp per side | reported variant only, because maker fills need a queue model |
| Slippage | 2 bp per side on the ten largest by trailing volume, 6 bp per side otherwise | `hl_edge.py` convention |
| Funding | as paid on the hold, hourly settlements, sign: a long pays when the rate is positive | never scaled |
| `cost_mult` | 1 (headline) and 2 (stress); multiplies fees and slippage only | funding stays as paid |
| Round trip, taker, top-10 coin | `2 x (4.5 + 2.0) = 13.0 bp` plus funding | |
| Round trip, taker, other coin | `2 x (4.5 + 6.0) = 21.0 bp` plus funding | |

Builder (`xyz:`) coins use their own fee schedule (growth `0.3 / 0.9`, standard `3.0 / 9.0` bp) and are out of scope for the first registration; HL native perps only.

### 1.5 Vetoes (`O4`, `H1`, `O2`) and the other safety rules

Each veto is evaluated with data visible at the decision time; each blocks **new entries only**; exits are never blocked.

| Veto | Condition (Chosen, using the engine's own thresholds) | Rationale |
|---|---|---|
| `O4` oracle-manipulation radar | `ALERT` or `CRITICAL` on the coin: no entry. `WATCH`: allowed at half size. | A manipulated oracle or mid corrupts drift, fill and exit. Engine multipliers 1.5 and 2.5 (`O4_WATCH_MULT`, `O4_ALERT_MULT`). |
| `H1` wash-volume score `s` | `s >= 0.40`: no entry (the engine starts widening at 0.40 and pulls at 0.80; a directional follow has no spread to widen, so the stricter edge is used) | The TWAP may be part of fake volume, and the ADV denominator is unreliable. |
| `O2` liquidation-cascade pressure `p` | `p >= 0.50` against `d`, or `p >= 0.80` in either direction: no entry | A cascade overwhelms a slicer's drift and makes the exit unreliable. Thresholds `O2_WIDEN_THRESHOLD = 0.50`, `O2_PULL_THRESHOLD = 0.80`. |
| Regime and stale data | stale, `NaN` or `Inf` telemetry fails closed: no entry | `docs/GROUND_TRUTH.md` section 6 |
| Hard Lines | We never place our own orders to move the TWAP's price, never front-run an order we can see being prepared for submission (only the already-public on-chain TWAP is used), and never coordinate with the TWAP's owner | Hard Line 1 |

### 1.6 Evidence plan

**Data.** Forward only: `twap_lifecycle` and `declared_flow` recorded by `fwd_desk` plus `data/live_hl`, once the recorder starvation noted in the earlier draft (`E13`/`Y05`) is fixed. **No result is read before at least 60 distinct TWAP events have accrued** (data floor carried from `strat_twap_metaorder.md`; no peeking before the count is reached).

**Split.** Development: first two thirds of events by receipt time. Locked holdout: final third, opened once, with the opening recorded in a file before it is read (`apex/validation/holdout.open_once`).

**Controls (all measured on the same recorded days):**

1. 200 random-side draws at the same event timestamps (kills "any entry at this time makes money").
2. 200 non-TWAP calm hours from the same calendar months with the same entry and exit clock (kills "this hour of day drifts").
3. Shuffled labels: permute `d` across events; the mean must centre on zero.
4. Time-shift control: the same event on the previous and next day at the same time of day.

**Reported, never gating:** per-coin split; US-hours versus other; maker-entry variant; drift curve versus minutes remaining; share of events stopped out; latency 130 ms versus 10 ms.

**Candidate grid for PBO (Chosen, fixed now):** `min_remaining` in `{10, 15, 30}` min x `min_adv_share` in `{0.0025, 0.005, 0.01}` x `exit` in `{scheduled end, end minus two slices}` = 18 variants. PBO by combinatorially symmetric cross-validation over this grid (`apex/validation/overfit.py`, `pbo_cscv(perf, n_splits=16)`).

### 1.7 Pass bar (pre-registered; every clause must hold)

| # | Clause | Value |
|---|---|---|
| 1 | Event data floor before any look | `>= 60` distinct TWAP events recorded |
| 2 | Traded events in the evaluated window | `>= 30` |
| 3 | Net Sharpe, development window, annualised on daily returns, taker, `cost_mult = 1` | `>= 0.75` (`DEV_SHARPE`); holdout `>= 0.5` (`HOLD_SHARPE`) |
| 4 | Deflated Sharpe at the firm trial count | `DSR >= 0.95` with `expected_max_sharpe(REGISTRY_TRIALS + 1, FIRM_VAR_SR)` |
| 5 | Probability of backtest overfitting over the section 1.6 grid | `PBO < 0.25` |
| 6 | Survives **2x costs** | net mean per event `> 0` and Sharpe `> 0` at `cost_mult = 2` |
| 7 | Survives **one bar (30 s decision step) late** | net mean per event `> 0` with entry delayed one grid step |
| 8 | Beats both random controls | above both by more than 2 standard deviations of the control distribution, and shuffled-label mean within 2 standard errors of zero |
| 9 | Max drawdown of the event series | `< 10%` of the sleeve's allocated notional |
| 10 | Causality | the `prefix_sha256` proof (section 4, G1 to G3) passes bit for bit |

**What clause 4 means in numbers `[derived from apex/backtest/metrics.py and apex/hl_edge.py]`.** The benchmark Sharpe that DSR deflates against is `expected_max_sharpe(321, FIRM_VAR_SR) = 0.1389` per day, which is **2.65 annualised**. Under a Gaussian approximation, a one-sided 95% pass needs these daily-series Sharpes:

| Daily observations `n` | 30 | 60 | 90 | 180 | 365 |
|---|---:|---:|---:|---:|---:|
| Minimum annualised Sharpe for `DSR >= 0.95` | 8.8 | 6.9 | 6.1 | 5.0 | 4.3 |

Clause 3 (0.75) is therefore not the binding one; clause 4 is. A genuine pass at these levels would itself be suspect under the firm rule "a high Sharpe is a bug until proven otherwise" and must trigger the bug hunt (controls, shuffled labels, prefix proof, a second reader) before anything else. The honest prior is that `TWAP-Follow` does **not** pass and is closed as a measured negative or kept as forward paper only. The bar is not loosened to change that.

### 1.8 `C04`: the TWAP x Fade veto

- Pinned logic: `evaluate_coupling4_weekend_fade_twap_veto`. For a proposed fade direction on a coin, veto when any visible, verified, `ACTIVE` TWAP on the same coin points the opposite way to the fade (`twap_direction == -fade_direction`), has time remaining, and has remaining notional of at least `$50,000` (`COUPLING4_DEFAULT_VETO_MIN_NOTIONAL_USD`).
- Test (one cluster, no capital of its own): on every recorded weekend-fade entry day, compare the fade's net result with the vetoed entries removed against the full set. Pass when the vetoed entries have a mean net result at or below zero, removing them does not lower the fade's Sharpe, and the veto fires on at most 15% of entries (a veto that blocks most of the book is a different strategy).
- Reads the same TWAP state as `TWAP-Follow`, so it carries the same causal rule (G1).

### 1.9 What `H10` and `H11` reuse

| | `H10` CEX spot delisting vs HL perp | `H11` index and ETF rebalance |
|---|---|---|
| Event clock | announcement receipt `<= t < spot_delist_effective_ms` | announcement receipt `<= t < effective rebalance close` |
| Direction | short the HL perp | `+1` inclusion or up-weight, `-1` exclusion or down-weight |
| Exit | at the spot effective time or the stop | at the effective rebalance close or the stop |
| Sizing and gates | `flow_calendar_and_twap_h9_h13.md` section 2 | section 3, including the already-priced-in discount |
| Shared with `TWAP-Follow` | cost model (1.4), vetoes (1.5), controls and pass-bar clauses 2 to 10 | same |
| Own data floor | at least 30 distinct delisting events | at least 30 distinct rebalance events |

Each is a separate registration and a separate trial. They are listed so that all three use one harness and one DSR denominator, not so that they are registered together.

## 2. `Depeg-With-Redemption`

### 2.1 Mechanism and counterparty

A stablecoin or liquid-staking token trades below its redemption value while a verifiable, contract-level redemption path at par (or at a contract-defined value) exists within a short, known window. The counterparty is the forced or panicked seller (a liquidated looper, an exiting holder, a thin-book dislocation). We buy the discount and redeem; the profit is the convergence, net of every cost of getting from the market price to the redemption.

This is **distressed debt with a hard rail test**: the discount is only ever worth buying if the claim is honoured. The standing warning in `STRAT_PEG_AND_YIELD_ARB.md` is the algorithmic-collapse pattern (UST, May 2022), where the "discount" is the market correctly pricing a claim that never pays.

### 2.2 The parity equation (pre-registered)

All quantities are in USD per unit of the asset, `Decimal` throughout (`docs/GROUND_TRUTH.md` section 0.2). Trade only when the parity margin `Pi` is positive after every term:

```
Pi = V_red - P_mkt - gas - swap_fee - redemption_fee - time_value_cost - counterparty_haircut   >  min_margin
```

| Term | Definition | Code field today |
|---|---|---|
| `V_red` | redemption value per unit, `1.00` for a USD stable or the contract-defined NAV for a liquid-staking token | `fair_redemption_value` |
| `P_mkt` | executable market price: the price we would actually pay for the full size including book impact, never the mid | `market_price` plus `slippage_bp` |
| `gas` | on-chain and bridge cost per unit, `gas_usd / units` | `gas_cost_usd` |
| `swap_fee` | entry fee and slippage to acquire the asset, per unit | `entry_fee_bp`, `slippage_bp` |
| `redemption_fee` | the rail's own fee, per unit | `redemption_fee_bp` |
| `time_value_cost` | `P_mkt x financing_apr x redemption_days / 365` | `financing_apr`, `redemption_days` |
| `counterparty_haircut` | `V_red x h`, where `h` is the haircut for the issuer, reserve and rail risk that a hard gate cannot remove (section 2.4) | **Gap G4:** not a field today |

`min_margin` is **Chosen** at `50 bp` of `P_mkt` (the code's `DEPEG_DEFAULT_MIN_NET_BP = 50`). In basis points, the code's `net_redemption_bp = gross_discount_bp - (entry_fee + slippage + redemption_fee + gas_bp + financing_bp)` is this equation without the haircut term. The annualised figure reported beside it uses `max(redemption_days, 0.25)` so an instant rail cannot divide by zero.

### 2.3 Hard refusals (fail closed; these are not parameters)

Any one of these makes the action `REJECT_INSOLVENT_OR_UNVERIFIED`, whatever the discount and whatever Coupling #6 says. All are pinned in `evaluate_depeg_redemption`:

| Refusal | Condition |
|---|---|
| No verified redemption rail | `redemption_rail_verified` is false (`NO_VERIFIED_ONCHAIN_REDEMPTION_RAIL`) |
| Bad contract | address is not a valid, non-zero EVM or Solana address (`INVALID_REDEMPTION_CONTRACT_ADDRESS`) |
| Paused | `redemption_paused` is true (`REDEMPTION_RAIL_PAUSED`) |
| Under-backed | `backing_ratio < 1.00` (`INSOLVENT_UNDERCOLLATERALIZED_BACKING`) |
| Too slow | `redemption_days > 14` (`REDEMPTION_WINDOW_EXCEEDS_MAX_DAYS`, `DEPEG_DEFAULT_MAX_REDEMPTION_DAYS`) |
| Stale telemetry | older than `max_age_ms = 300,000` (fails closed with an error) |

Non-solvency skips (`SKIP`): not below the entry threshold (`price / V_red >= 0.97`, `DEPEG_DEFAULT_MAX_ENTRY_PRICE`), no positive discount, redemption capacity below our size, net edge below `min_margin`.

**Algorithmic and unbacked designs are out of scope by construction.** There is no discount deep enough to buy an unbacked or algorithmic stable, and the module never averages down into one. This is the rule that keeps the strategy from catching a falling knife; it also means the expected number of qualifying events is small.

**Unproven redemption is also a refusal.** A rail is `verified` only when the full path (mint or redeem contract, caller eligibility, fee, capacity, delay) is read from the contract or the issuer's published terms by the recorder and stored with its hash. Eligibility matters: a rail open only to whitelisted or institutional accounts is not a rail for us unless we hold that eligibility, and that is the owner's act (Hard Line 2).

### 2.4 Verified redemption rails (to be re-read from source at registration)

The repo names the rail families; none of the live parameters below is established in the repo, so the registration must fetch and hash each one before the first observation.

| Rail | What must be read and stored | Status in the repo |
|---|---|---|
| **Maker / Sky Peg Stability Module** (stable to stable at a fixed ratio) | PSM contract, swap ratio, `tin` and `tout` fees, current capacity, pause flag | PSM-type rails appear in `STRAT_PEG_AND_YIELD_ARB.md` (instant PSM redemption, `D = 0`) and the stablecoin-depeg bot (`stablecoin_depeg_bot/psm_depeg_scanner.mjs`); live parameters `[NOT ESTABLISHED]` |
| **Circle USDC primary mint and redeem** | whether the path is open to an entity like ours, fee, settlement delay, banking-hour limits | Cited as the SVB-weekend example in `STRAT_PEG_AND_YIELD_ARB.md`; eligibility and fees `[NOT ESTABLISHED]` |
| **Ethena (USDe, sUSDe) and Curve-style secondary pools** | redemption eligibility and cooldown for the staked form, backing and custody disclosure, pool depth and virtual price | `STRAT_PEG_AND_YIELD_ARB.md` carries `USDe` and `sUSDe`; live terms `[NOT ESTABLISHED]` |
| **Liquid-staking unstake queues** (`wstETH`, `weETH`, `jitoSOL`, `kHYPE`, `stHYPE`) | queue length, unstake delay, instant-unstake fee | `apex/alpha/lst_peg_yield_arb.py`; live terms `[NOT ESTABLISHED]` |

The **counterparty haircut `h`** (Gap G4) is set per rail from the evidence the recorder stored, not guessed: reserve composition and attestation age, custodian concentration, redemption concentration (is one bank or one chain the single point of failure), historical pause incidents, and the rail's time-to-honour in past stress. Starting values are **Chosen** conservatively and are part of the registration: `h = 50 bp` for an on-chain over-collateralised PSM, `h = 100 bp` for an issuer redemption with a bank rail, `h = 200 bp` for a synthetic-dollar form whose backing depends on a derivatives hedge. A rail with no stored evidence has no `h` and is a hard refusal, not a high haircut.

### 2.5 Coupling `C06` (`Distress x Carry`)

Pinned in `evaluate_depeg_redemption`: only after **every** gate above has passed, and only when a perp market exists, pair the spot buy with a long perp leg when the hourly funding is at or below the panic threshold (`COUPLING6_MIN_NEG_FUNDING_HOURLY = -0.0002`, that is -2 bp per hour, panic shorts paying longs). Pair size is at most `0.50` of the spot leg (`COUPLING6_DEFAULT_MAX_PAIR_RATIO`). `C06` can never override a failed solvency or rail check, and its funding bonus is reported separately so the depeg result can be read without it. The engine-level fusion threshold in `apex/cross_engine_signal_fusion.py` (`C06_MIN_FUNDING_ANN_PCT = 20`) is a separate signal gate; the two constants are reconciled in the registration so one number decides.

### 2.6 Evidence plan and pass bar

**Reality check on sample size.** Qualifying events (a depeg below 0.97 with a verified, solvent, fast rail) are rare. The registration therefore cannot rely on a long daily series. It uses **event-level evidence** and says so.

**Data.** Historical depeg episodes assembled from public on-chain price history and issuer notices, each classified **before** any return is looked at into: rail verified and honoured (eligible), rail not verified, or not honoured (the counter-examples, kept in the sample as losses). Survivorship is the main risk: the sample must include the episodes where redemption failed or paused, scored at the loss they would have caused, or the result is a lie. Forward recording of live depegs continues alongside. Recorder: the R1 and I2 style public-feed recorders (`apex/live_recorders_suite.py`); no key, no order.

**Controls.** (1) The same entry rule applied to **all** sub-0.97 prints with the rail gate removed (shows what the gate is worth). (2) Random entry dates on solvent stables with the same holding time. (3) Shuffled outcomes across episodes.

**Pass bar (every clause required):**

| # | Clause | Value |
|---|---|---|
| 1 | Distinct eligible episodes | `>= 30`, with the failed-rail episodes included at their realised loss |
| 2 | Net per episode after the full parity equation, including `counterparty_haircut` | mean `> 0` with t `>= 2.0`, and every episode scored at executable `P_mkt`, not the mid |
| 3 | Net Sharpe of the episode-ordered return series | `>= 0.75` |
| 4 | Deflated Sharpe at the firm trial count | `DSR >= 0.95`; same arithmetic as `TWAP-Follow` clause 4, with the sample-size table recomputed for the number of episodes |
| 5 | PBO over a fixed grid of `max_entry_price_ratio` `{0.95, 0.97, 0.985}` x `max_redemption_days` `{3, 7, 14}` | `< 0.25` |
| 6 | Survives **2x costs** (fees, slippage, gas, haircut) | mean per episode still `> 0` |
| 7 | Survives **one bar late** (entry one decision step after the first qualifying print) | mean per episode still `> 0` |
| 8 | Worst single episode | loss no larger than 3x the mean winning episode, and no episode loses more than the stated size cap of the sleeve |
| 9 | Beats controls | above the rail-gate-removed control and the random-date control by more than 2 standard deviations |
| 10 | Causality | the depeg prefix proof passes bit for bit (G2) |

Honest expectation: with a small `n` the DSR clause will be hard to meet and the likely verdict is "not enough evidence": the strategy stays on paper with the hard refusals live, which is the safe outcome and still keeps the monitor and the vetoes running. A pass is never asserted from the survivors.

### 2.7 Execution and risk constraints if it ever passes

- Size inside the rail's stated capacity (`redemption_capacity_usd >= position_notional_usd`) and inside a per-asset cap set by the owner. No averaging down.
- Exit rules: redeem when the rail is open; if the rail pauses or the backing ratio drops below `1.00` after entry, **reduce, never add**, and do not wait for par (a risk reduction is never blocked).
- Idempotent client order ids, reconcile before any retry, no blind re-send (`docs/GROUND_TRUTH.md` section 0.2).
- Real-money orders need the owner's go per module (Hard Line 3), funding and keys are the owner's act (Hard Line 2), and Drift stays refused on every route.

## 3. Registration checklist (for the main agent)

1. Read this file and the three source drafts named at the top.
2. Create the registration entries in `docs/HL_EDGE.md` (one cluster each: `TWAP-Follow`, `C04`, `Depeg-With-Redemption`; `H10` and `H11` separately) **before** any real-data run, and raise `REGISTRY_TRIALS` by the number actually registered in `apex/trials.py` together with the lockstep test.
3. Resolve gaps G1 to G5 (section 4) in code **before** the first read of any development data.
4. Record each holdout opening in a file before reading (`apex/validation/holdout.open_once`).
5. Nothing here authorises a live order, a key, a deployment or funding; those remain the owner's acts.

## 4. Gaps to close before the first run

| ID | Gap | Why it matters |
|---|---|---|
| **G1** | `TwapOrder` holds `status` and `remaining_notional_usd` as single fields. In a replay they must be rebuilt from the child-fill log at the decision time, not read from the finished record, and `flow_calendar_prefix_sha256` must be tested with a mutated future fill log, not only with mutated future declarations. | Final status and remaining size are lookahead. |
| **G2** | `flow_calendar_prefix_sha256` covers `H9` events and TWAP orders only. A depeg prefix proof (changing price, backing ratio, pause flag or capacity after the cutoff must leave the digest unchanged) does not exist. | Clause 10 of section 2.6 cannot be met without it. |
| **G3** | No prefix proof for `H10` and `H11` windows. | Needed before their own registrations. |
| **G4** | `counterparty_haircut` is not an input of `evaluate_depeg_redemption`. The code's `net_redemption_bp` omits it. | The pre-registered parity equation needs it, and the per-rail haircut evidence must be stored with a hash. |
| **G5** | `O4`, `H1` and `O2` inputs are not arguments of `evaluate_twap_follow`; the vetoes in section 1.5 must be applied by the caller or added as arguments with fail-closed defaults. | Section 1.5 is not enforced by the scorer today. |

## 5. Constants referenced (so a test can pin them)

`TWAP_DEFAULT_VISIBILITY_DELAY_MS = 5,000`, `TWAP_DEFAULT_MIN_REMAINING_MIN = 15`, `TWAP_DEFAULT_MIN_ADV_SHARE = 0.005`, `COUPLING4_DEFAULT_VETO_MIN_NOTIONAL_USD = 50,000`, `DEPEG_DEFAULT_MAX_ENTRY_PRICE = 0.97`, `DEPEG_DEFAULT_MAX_REDEMPTION_DAYS = 14`, `DEPEG_DEFAULT_MIN_BACKING_RATIO = 1.00`, `DEPEG_DEFAULT_MIN_NET_BP = 50`, `HL_TAKER_FEE_BP = 4.5`, `HL_MAKER_FEE_BP = 1.5`, `O2_WIDEN_THRESHOLD = 0.50`, `O2_PULL_THRESHOLD = 0.80`, `H1_WIDEN_THRESHOLD = 0.40`, `H1_PULL_THRESHOLD = 0.80`, `O4_WATCH_MULT = 1.5`, `O4_ALERT_MULT = 2.5`, `REGISTRY_TRIALS = 320` (unchanged by this file).

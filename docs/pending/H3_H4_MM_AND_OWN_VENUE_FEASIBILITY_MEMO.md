# Feasibility Memo (Track E #5): H3 Two-Sided Market Making and H4 Own-Venue (HIP-3) Deployment

- **To:** Owner (Haki). **Date:** 2026-12-01. **Wave:** 43-B, pure Lane A, documentation only.
- **Source of the ask:** `docs/APEX_MASTER_STRATEGY.md` section 15, Track E item 5: "H3 market-making and H4 own-venue: a feasibility note to the owner (capital, staking, risk) before any build."
- **Builds on, does not replace:** `docs/FEASIBILITY_H3_MM_AND_H4_OWN_VENUE.md` (the 2026-11-29 memo). That memo gave the first capital and fee tables. This one adds (a) the exact per-fill break-even algebra, (b) the pull triggers read from the code that exists, (c) the capital ceiling the live risk limits impose, and (d) a Go / No-Go per line with the evidence that would change it.
- **Status:** a draft for the owner. Nothing here is registered. `docs/HL_EDGE.md` and `apex/trials.py` (`REGISTRY_TRIALS = 320`) are untouched. No capital, key, order, account or deployment is requested or implied.

## 0. Bottom line

| Line | Verdict | Why, in one sentence |
|---|---|---|
| **H3A** APEX prop market making on public books (HL, hedged on Binance / Bybit / OKX) | **GO for shadow only, NO-GO for live money** | The one measured test lost money because the 30 s adverse-selection markout (1.90 bp) is six times the maker fee it tried to save; only a Tokyo-speed pull filter plus a rebate or wide-spread market can turn it positive, and that is not yet shown. |
| **H3B** Quoting on Intafaced's own order book (house market making) | **NO-GO until staged gates open** | The own book boots only with the custody layer on, which is off at launch; it also makes APEX the counterparty to Intafaced customers (conflict C2) and needs counsel on C1 to C3 and L6. |
| **H4A** Deploy our own HIP-3 perp market | **NO-GO (defer)** | At 500,000 HYPE the stake alone is between 30x and 120x the largest capital the live order path accepts (`HARD_CAP_USD` = $250,000), and the fee share needs more daily volume than Intafaced's builder-code business needs to earn the same dollars with no stake. |
| **H4B** Launchpad creator-fee programmes | **Not a trading module** | Only ever a fully disclosed brand launch the owner chooses; anything else touches Hard Line 1. |

What the owner is asked to decide is in section 5. Everything else is evidence.

### Evidence labels used below

| Label | Meaning |
|---|---|
| `[MEASURED]` | A result recorded in `docs/HL_EDGE.md` before this memo; numbers copied, not re-run. |
| `[LOCKED]` | A constant pinned in code or in `AGENTS.md` (locked 2026-11-23 Intafaced split), e.g. `INTAFACED_LOCKED_SPEC` in `apex/desk/intafaced_adapter.py`. |
| `[REPO-CITED]` | Written in a repo doc from a venue page, but the repo itself says it is not re-verified (`docs/GROUND_TRUTH.md` sections 1.1 and 8). Re-check on the venue before money. |
| `[DERIVED]` | Algebra on the labelled inputs; the arithmetic is shown. |
| `[ASSUMED]` | An illustrative input chosen here; it is not data and must be replaced by a measurement. |
| `[NOT ESTABLISHED]` | Not in the repo. Listed so nobody fills it from memory. |

## 1. What already exists (so nobody rebuilds it)

| Piece | Where | What it is | What it is not |
|---|---|---|---|
| Offline quote research with DEFCON ladder, VPIN, OBI, oracle drift, signed markouts | `apex/mm_quoting_engine.py` | `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`. DEFCON size and spread multipliers: 5 = (1.00, 1.00), 4 = (0.75, 1.20), 3 = (0.50, 1.50), 2 = (0.25, 2.00, reduce-only), 1 = (0.00, 2.00, reduce-only). Refuses payloads carrying customer, client-order, secret or key fields. | An order path. |
| Intafaced house MM desk: Avellaneda-Stoikov quotes with toxic-flow overlays, exact `Decimal` | `apex/desk/intafaced_mm_engine.py` (Wave 41-E) | Pull and widen rules in section 2.4. `THREE_PLANE_ISOLATED = True`. Refuses customer-order keys. | A live quoter. |
| Locked Intafaced economics and 14-venue hedge routing | `apex/desk/intafaced_adapter.py` | `INTAFACED_LOCKED_SPEC`: perp builder fee 2.5 bp, all-in taker 7.0 bp (4.5 + 2.5, checked at import), spot builder 10 bp, margin warning 0.80, one-click cap $10,000, `builder_fee_accrues_to_apex = False`, `apex_reads_customer_orders = False`, `apex_holds_customer_funds = False`. Hedge candidates: Hyperliquid, Bybit V5, OKX V5, Binance USD-M, Coinbase Advanced / International; Drift is permanently blocked; MT5 is demo only. | A hedge executor. |
| Structural-hole scorers H1 to H16, exact decimal point-in-time replay | `apex/detective_file_h1_h16_engine.py` | H3 and H4 sit in families `trade_against_fakers` and `own_the_venue`. Offline only. | Evidence of profit. |
| Real-MM and speed-hole models | `apex/real_mm_and_speed_holes.py`, `docs/pending/mm_and_speed_holes_h3_h14_h16.md` | Includes the `no_wash_self_match = True` rule. | Live. |
| House-MM engine spec | `docs/pending/INTAFACED_HOUSE_MM_ENGINE_SPEC.md` | Design for the desk above. | A registration. |

## 2. H3: two-sided market making

### 2.1 The measured baseline `[MEASURED]`

`docs/HL_EDGE.md` section 102, cluster 274 `xyz_mm`, registered 2026-11-19 and run 2026-11-20: 74 growth-mode builder markets, 12 days (8 development), 584 market-days, about 402,000 simulated queue fills, maker fee 0.3 bp. Every variant lost: gated -1.73 bp per dollar quoted (t -31.9), plain -1.79, random -1.80, skew -1.78. The 30 s markout was about -1.9 bp for all four. At the standard 3.0 bp builder maker fee the loss is about -4.5 bp per dollar. All 74 markets lose; holdout not opened; no paper book runs. Reading recorded there: the cheap fee was not the missing piece, the quotes are picked off.

### 2.2 Per-fill algebra `[DERIVED]`

For one passive fill, in bp of the filled notional:

```
pi = h - A - f - phi*c_h - d
```

- `h` half-spread captured against the mid at the fill;
- `A` the 30 s adverse-selection markout, entered as a positive loss;
- `f` the maker fee paid (a rebate is negative);
- `phi` the share of the fill laid off by crossing on a hedge venue, `c_h` that venue's taker fee plus slippage;
- `d` funding and carry on the inventory while held (hourly funding on HL, `docs/GROUND_TRUTH.md` section 1.1).

Break-even adverse selection is `A* = h - f - phi*c_h - d`. Required half-spread is `h* = A + f + phi*c_h + d`.

Backing `h` out of the measurement: `-1.73 = h - 1.90 - 0.30`, so the quotes captured `h = 0.47 bp`. Cross-check at the standard fee: `0.47 - 1.90 - 3.00 = -4.43`, which matches the recorded "about -4.5". So the measurement is internally consistent and its implied capture is under half a basis point.

**Break-even adverse selection `A*` (bp), no hedge (`phi = 0`, `d = 0`).** The measured `A` is 1.90, so a cell is viable unfiltered only if `A*` exceeds 1.90 with margin.

| Half-spread captured `h` | `f` = 1.5 (HL base maker) `[REPO-CITED]` | `f` = 0.3 (xyz growth maker) | `f` = 0.0 (top volume tier) | `f` = -0.1 (rebate) | `f` = -0.3 (rebate) |
|---:|---:|---:|---:|---:|---:|
| 0.47 (implied by the measurement) | -1.03 | +0.17 | +0.47 | +0.57 | +0.77 |
| 1.50 | 0.00 | +1.20 | +1.50 | +1.60 | +1.80 |
| 3.00 | +1.50 | +2.70 | +3.00 | +3.10 | +3.30 |
| 6.00 | +4.50 | +5.70 | +6.00 | +6.10 | +6.30 |

Unfiltered, only the wide-spread cells clear 1.90: roughly `h >= 2.7` at zero fee, `h >= 3.4` at the base maker fee (a quoted spread near 6.8 bp). That is why the earlier memo found only new listings and wide pools viable, and why liquid majors at base tier are not.

Required half-spread for `A = 1.90`:

| `f` (bp) | 1.5 | 0.8 | 0.0 | -0.1 | -0.3 |
|---|---:|---:|---:|---:|---:|
| `h*` | 3.40 | 2.70 | 1.90 | 1.80 | 1.60 |
| Full quoted spread | 6.80 | 5.40 | 3.80 | 3.60 | 3.20 |

If a quarter of each fill is hedged by crossing at a 5.0 bp taker venue (`phi = 0.25`, base tier, `[REPO-CITED]` in `apex/venue_profiles.py` and unverified), add 1.25 bp to every `h*` above.

### 2.3 How good must the pull filter be? `[ASSUMED]` model, `[DERIVED]` output

A pull rule removes fills before they happen. Model: a share `s` of fills is toxic with markout `-m_T`; the rest are benign with markout `+m_B`; the unfiltered mean is the measured `A = 1.90`. A rule with recall `r` (share of toxic fills avoided) and false-pull rate `q` (share of benign fills lost) leaves:

```
A_eff = ((1-r)*s*m_T - (1-q)*(1-s)*m_B) / ((1-r)*s + (1-q)*(1-s))
```

Assumed, not measured: `s = 0.25`, `m_B = 0.5 bp`, which implies `m_T = 9.1 bp` so that `A = 1.90`. Required recall for `A_eff <= A*`:

| Target `A*` (bp) | Cell it represents | Recall needed at `q = 0.10` | Fills kept | Recall needed at `q = 0.30` | Fills kept |
|---:|---|---:|---:|---:|---:|
| 0.17 | `h = 0.47`, `f = 0.3` (xyz growth) | 79.7% | 72.6% | 84.2% | 56.4% |
| 0.47 | `h = 0.47`, `f = 0.0` | 69.7% | 75.1% | 76.4% | 58.4% |
| 1.00 | `h = 1.0`, `f = 0.0` | 50.0% | 80.0% | 61.1% | 62.2% |
| 1.60 | `h = 3.1`, `f = 1.5` (HL base tier, wide market) | 24.4% | 86.4% | 41.2% | 67.2% |

Reading: on a narrow book the filter must remove about 70 to 80 percent of toxic fills while barely hurting benign ones. That is a very strong predictor. The 130 ms PC cannot be that predictor; a Tokyo server (`< 10 ms`) quoting against a faster signal (`leadlag_mm` cluster 273, `oracle_lead` cluster 275) is the registered route, and neither has a recorded verdict yet. On a wide book the same filter needs about a quarter recall, which is why the wide-spread cell is the only one worth a pilot.

### 2.4 Toxic-flow pull triggers (read from the code) `[LOCKED]` in `apex/desk/intafaced_mm_engine.py`

| Trigger | Widen | Pull | Source constants |
|---|---|---|---|
| **O2** liquidation-cascade pressure `p` | `p >= 0.50`: spread x `(1 + 2p)` | `p >= 0.80`: pull the run-over side (down-cascade pulls the bid, up-cascade pulls the ask; direction unknown pulls the inventory-increasing side, or both when flat) | `O2_WIDEN_THRESHOLD`, `O2_PULL_THRESHOLD`, `O2_WIDEN_SLOPE` |
| **O4** oracle-manipulation alert | `WATCH`: x1.5 | `ALERT`: x2.5 and reduce-only skew of 3 bp toward flat; `CRITICAL`: pull both sides | `O4_WATCH_MULT`, `O4_ALERT_MULT`, `REDUCE_ONLY_SKEW_BP` |
| **H1** wash-volume score `s` | `s >= 0.40`: spread x `(1 + 3s)` | `s >= 0.80`: pull both sides (never quote into fake volume) | `H1_WIDEN_THRESHOLD`, `H1_PULL_THRESHOLD`, `H1_WIDEN_SLOPE` |
| **30 s markout** (negative = adverse) | below -5 bp: x `(1 + (-5 - m)/5)`, so -6 bp gives x1.2 | at or below -15 bp: pull that side | `MARKOUT_TOXIC_BP`, `MARKOUT_SEVERE_BP`, `MARKOUT_WIDEN_STEP_BP` |
| **Inventory** | none | at or past `max_inventory_units`: pull the inventory-increasing side | engine argument |
| **Combined cap** | x8 maximum | an invalid or crossed book pulls both sides (fail closed) | `MAX_WIDEN_MULTIPLIER` |

Two cautions the numbers force. First, the -5 bp and -15 bp markout triggers are tail controls: the measured mean is -1.9 bp, so they fire on a bad stretch after the fact; they limit damage and are not the edge. The edge has to come from a leading signal (O2, H1, the oracle or Binance move), measured as recall in the table above. Second, `DEFAULT_MAKER_FEE_BP = 1.5` in the engine is the unverified base tier; replace it with the account's actual fee before reading any shadow P&L.

### 2.5 Intafaced economics, and why the builder fee is not APEX's revenue `[LOCKED]`

- A customer taker pays 7.0 bp all-in on perps: 4.5 bp Hyperliquid taker plus 2.5 bp Intafaced builder fee (`0.025%` + `0.045%` = `0.070%`). Spot builder fee is 10 bp.
- That 2.5 bp accrues to Intafaced's standard-mode builder-fee address (Plane 2). `builder_fee_accrues_to_apex` is `False`. APEX also never pays a builder fee on its own orders (`CCXT_QUIET = {"builderFee": False, ...}`, `apex/desk/execution.py`).
- So H3 P&L is counted at APEX's own maker fee only. Counting the 2.5 bp as MM revenue would double count another plane's money, and any model that does so is wrong.
- Illustration of the separate Plane 2 business, for scale only: `$10M/day` of routed perp volume yields `$2,500/day` (`$912,500/yr`) with no stake and no inventory risk. It needs a 100 USDC standard-mode address (`docs/INTAFACED_APEX.md` section 3).

### 2.6 Capital and the margin ceiling `[LOCKED]` limits, `[DERIVED]` sizing

The live order path caps each coin at 5% of equity, gross at 2.0x, and refuses any order that takes real margin use past `MARGIN_MAX = 0.80` (`docs/GROUND_TRUTH.md` section 4; the same 0.80 is `margin_warning_frac` in the locked Intafaced spec and `margin_ceiling_frac` on every hedge candidate). Mainnet equity is bounded by `HARD_CAP_USD = $250,000`.

For per-pair inventory cap `I` and `N` pairs, equity must satisfy `E >= I / 0.05` (per-coin cap) and `E >= N*I / 2.0` (gross cap):

| `I` (per pair) | `N` = 5 | `N` = 10 | `N` = 15 | Binding rule |
|---:|---:|---:|---:|---|
| $2,500 | $50,000 | $50,000 | $50,000 | per-coin 5% |
| $5,000 | $100,000 | $100,000 | $100,000 | per-coin 5% |
| $10,000 | $200,000 | $200,000 | $200,000 | per-coin 5% |

The per-coin cap binds at every row, so a market maker holding $2,500 of inventory needs $50,000 of equity under today's limits, and $10,000 per pair uses 80% of the $250,000 hard cap. Two consequences: (1) market making cannot share the trend-and-carry book's account or limits; it needs its own unified-mode account (Plane 3) and its own limit profile, and changing live limits needs the owner's explicit go (`AGENTS.md`, Hard Line 3); (2) the Stage 1 pilot range in the earlier memo (`$35,000` to `$70,000`) is consistent with this algebra.

Hedge legs sit on other venues with their own margin pools (`apex/desk/intafaced_adapter.py` marks each as its own pool), so there is no cross-venue netting: hedged working capital is the sum of the pools, not the maximum.

**Daily dollars for scale `[DERIVED]`** (`V` = filled notional per day, `pi` = net bp per dollar):

| `V` per day | `pi` = -1.73 (measured) | 0.0 | +0.3 | +0.6 | +1.0 |
|---:|---:|---:|---:|---:|---:|
| $500,000 | -$86 | $0 | $15 | $30 | $50 |
| $2,000,000 | -$346 | $0 | $60 | $120 | $200 |
| $10,000,000 | -$1,730 | $0 | $300 | $600 | $1,000 |
| $35,700,000 | -$6,176 | $0 | $1,071 | $2,142 | $3,570 |

At pilot scale the upside is tens to low hundreds of dollars a day; the loss at the measured edge is of the same size and grows linearly. The case for H3 is a rebate-tier option on scale, not a pilot income stream.

### 2.7 Venue reach and the hedge leg `[REPO-CITED]`

- The PC reaches Hyperliquid through the APEX app and Binance spot only. OKX failed DNS on 2026-11-19 (`docs/GROUND_TRUTH.md` section 1.2). Bybit and OKX hedges therefore wait for the Tokyo server and the owner-opened accounts; routing around a block is never an option.
- `HEDGE_CANDIDATE_VENUE_IDS` lists five venues; all are dry-run planning rows (`live_order_capable = False`). Only Hyperliquid is on the Lane B live path.
- Fees for Binance (5.0 / 2.0 bp), OKX (5.0 / 2.0), Bybit (5.5 / 2.0) are base tier and unverified (`apex/venue_profiles.py`).

### 2.8 Three-plane isolation, applied to H3 `[LOCKED]`

| Rule | Consequence for market making |
|---|---|
| Plane 1, customers: self-custody; APEX has no read or write access to customer orders, prepare queues, balances or liquidation triggers. | No quoting input may come from Intafaced order flow. The engines refuse keys containing `customer`, `clientorder`, `userorder`, `privateflow` and similar (`_FORBIDDEN_KEY_PARTS` in `apex/mm_quoting_engine.py`; `_CUSTOMER_ORDER_KEY_TOKENS` in `apex/desk/intafaced_mm_engine.py`). Public L2, trades, oracle, funding and recorded markouts only. Aggregates, delayed and without identifiers, only under a written data policy (R6, conflict C1). |
| Plane 2, builder-fee address: standard mode, separate address, fee income only. | Never the quoting account; never funds inventory; revenue is not APEX P&L. |
| Plane 3, APEX: unified mode, trade-only agent key, cannot withdraw, own caps. | The only plane that quotes. A separate account from the trend-and-carry book. |
| Own book on Intafaced (`svc-matching`) is off unless custody is on. | H3B cannot start before the custody decision; quoting there makes APEX a counterparty to customers (C2) and must satisfy the house-desk fairness ADR (C3, no queue advantage, kill-first rule). No wash self-match, ever (`no_wash_self_match = True`; Hard Line 1). |
| Disclosure and licensing: conflicts C1 to C3 and licensing L1 and L6 in `docs/INTAFACED_APEX.md` sections 6 and 7. | Counsel answers before H3B. This memo does not resolve them. |

### 2.9 Shadow gate for H3A: the registered bar plus four economic floors (a proposal; registration is the main agent's job)

The statistical gate already exists in `docs/pending/mm_and_speed_holes_h3_h14_h16.md` (H3 row): at least 7 days (56 for `maker_46_243`) at 10 ms Tokyo latency on public L2, trades and a lead-venue mid no older than 5 s; net P&L above zero with t at least 2.0; above both controls (quotes never pulled, quotes pulled at a matched random rate) with paired t at least 2.0; zero self-matches; a locked final third positive at 1x and 2x maker fees; DSR above 0.90 at the firm `REGISTRY_TRIALS`. Nothing here loosens it. This memo adds four floors that the section 2.2 to 2.6 algebra says are necessary before anyone considers capital:

1. **Real fee, not the default.** Score at the account's verified maker fee, not `DEFAULT_MAKER_FEE_BP = 1.5`; also read at the fee tier the volume would actually earn.
2. **Edge floor.** Net `pi >= +0.25 bp` per dollar after fees, so a tenth of a basis point of fee drift cannot flip the sign.
3. **Break-even margin.** Measured `A_eff <= A* - 0.25` for the cell traded (section 2.2), reported per market. A single-market pass is a lead, not a pass.
4. **Filter keeps volume.** The pull rules keep at least 50% of fills; a rule that quotes nothing is not a result, and the recall and false-pull rates behind the pass are published beside it (section 2.3).

Draft status only: the holdout is opened once and recorded before reading, and nothing runs until the main agent merges a registration. The honest prior is a loss on liquid majors at base tier and a possible pass only on wide-spread markets.

## 3. H4: deploying our own HIP-3 market

### 3.1 Requirements as the repo records them `[REPO-CITED]`

- **Stake:** 500,000 HYPE staked by the deployer for at least 183 days, slashable (`docs/INTAFACED_APEX.md` section 3 and R9, fetched from Hyperliquid's docs 2026-11-17); `docs/DIRECTION.md` adds that the stake is held 30 days after markets halt. The earlier memo flags that governance can move this; the live figure must be read from the venue.
- **Deployer controls:** the deployer sets the oracle, leverage, margin mode and fee share (up to 50% of collected fees).
- **Deployer auction and gas cost `[NOT ESTABLISHED]`:** the repo has no figure for the deployment auction, its cadence, or any one-off cost. Carry it as an unknown line item until read from the venue; it can only add to the numbers below.
- **Builder-fee interaction `[NOT ESTABLISHED]`:** `docs/INTAFACED_APEX.md` states it is unknown whether a front-end builder fee applies on HIP-3 markets. Do not assume Plane 2 fees stack.
- **Intafaced's own rule:** an ADR (`docs/adr/2026-09-03-protocol-rails-until-intachain.md`) bans HIP-3 and HyperEVM as the protocol home until the owner supersedes it. The adapter does not touch HIP-3 markets.

### 3.2 Capital against what the system can hold `[DERIVED]`

`stake_usd = 500,000 x HYPE price`. The live order path never accepts more than `HARD_CAP_USD = $250,000`.

| HYPE price | Stake (USD) | Multiple of `HARD_CAP_USD` | Annual hurdle at 8% cost of capital + $250,000 operations `[ASSUMED]` | Per day |
|---:|---:|---:|---:|---:|
| $15 | $7,500,000 | 30x | $850,000 | $2,329 |
| $25 | $12,500,000 | 50x | $1,250,000 | $3,425 |
| $40 | $20,000,000 | 80x | $1,850,000 | $5,068 |
| $60 | $30,000,000 | 120x | $2,650,000 | $7,260 |

The 8% cost of capital and the $250,000 yearly operations cost (oracle operator, monitoring, legal, 24/7 cover) are illustrative inputs, not data. The stake itself is also unhedged HYPE exposure unless offset with a perp short, which adds funding and margin cost on top.

### 3.3 Fee-share math against Intafaced's existing builder-fee business `[DERIVED]` from `[LOCKED]` and `[REPO-CITED]` inputs

Per dollar of traded volume, deployer revenue `b` bp depends on the fee mode: standard HIP-3 fees are 2x the base fee (9.0 bp taker, 3.0 bp maker) and the deployer keeps up to 50%; growth mode cuts total fees by 90% (0.9 bp taker). So at most `b = 4.5` bp of taker volume in standard mode and `b = 0.45` in growth mode (`docs/GROUND_TRUTH.md` section 1.1; `apex/hl_xyz.py`). Compare the already-active line: `2.5 bp` on perps, `10 bp` on spot, on any Hyperliquid market the customer trades, with a 100 USDC address and no stake.

Daily volume needed to cover the hurdle, `V = (hurdle / 365) / (b / 10,000)`:

| HYPE price | `b` = 0.45 (growth) | `b` = 2.0 (blended) | `b` = 4.5 (standard, taker) | Builder-code volume (2.5 bp) for the same dollars |
|---:|---:|---:|---:|---:|
| $15 | $51.8M | $11.6M | $5.2M | $9.3M |
| $25 | $76.1M | $17.1M | $7.6M | $13.7M |
| $40 | $112.6M | $25.3M | $11.3M | $20.3M |
| $60 | $161.3M | $36.3M | $16.1M | $29.0M |

Reading: only the standard-mode column beats the builder-code column on volume needed, and it does so only if every dollar is taker volume on our own market, customers choose that market, and fees are not driven to growth mode by incumbents. Incumbents (`xyz`, `io`, `para`) already run growth mode on most markets (132 of 143 `xyz` markets on 2026-11-06), which pushes the realistic column to the growth-mode one. Manufacturing volume to close the gap is Hard Line 1 and is not available.

### 3.4 Oracle, liquidation and operational risk

- The deployer publishes the oracle. A stale or wrong feed is a slashing cause and a live-money loss for every trader on the market; thin-oracle manipulation (the Mango and JELLY patterns in `docs/APEX_MASTER_STRATEGY.md`) is the standing attack. Equity-style markets add halts, splits, dividends, delistings and weekend or off-hours behaviour (`docs/GROUND_TRUTH.md` section 1.1: builder stock oracles follow the real price only while the underlying trades).
- Liquidation and auto-deleverage mechanics are the venue's, but the deployer owns the market parameters (leverage, margin mode), so a poor setting is the deployer's incident.
- APEX has no 24/7 oracle operator, no on-call, and no incident runbook for a public market; the Intafaced side has no deployment, secrets manager or alerting yet (`docs/INTAFACED_APEX.md` section 2.3).
- One slashing event costs a stake worth multiples of years of modelled fee revenue.

### 3.5 Regulatory and Hard Lines 1 to 5

| Hard Line | Effect on H4 |
|---|---|
| 1. No creator-side deception, no price-pushing | The cold-start problem invites self-volume. Not available. A market we operate and then trade in size on also raises the oracle-push question; APEX and the deployed market would need a written separation. |
| 2. Keys, funding and mainnet arming are the owner's act | Staking 500,000 HYPE and funding it are the owner's acts alone; no agent holds or moves them. |
| 3. Real-money orders need the owner's go, per module | Any market-making on our own market needs its own go. |
| 4. Register before running; report only what is measured | No H4 number here is measured. The hurdle table is arithmetic on assumed inputs. |
| 5. Do not degrade the running stack | Oracle publication and a deployer account must not share hosts, keys or limits with the trading runners. |

Counsel flags, raised once and not resolved here: whether operating a perp market is a different permission from earning a builder fee (L1, L2); jurisdictions Hyperliquid restricts (L3); and what must be separated and disclosed when the platform trades on a venue it routes users to (L6). The Intafaced three-plane isolation also means APEX may not become the party that sees customer orders on a market it deploys.

### 3.6 Go / No-Go and the evidence that would change it

**H4A: NO-GO (defer).** Revisit only when all of these hold:

1. The live on-chain stake requirement is read from the venue and is at least 10x lower, or a pooled-stake partner shares the bond and the oracle obligation under a written agreement.
2. Intafaced routed volume has run for at least 90 days with reconciled builder-fee income, so there is real flow to move onto a market we operate.
3. The owner supersedes the 2026-09-03 ADR in writing.
4. Counsel has answered L1, L2, L3 and L6 in writing.
5. A 24/7 oracle operator and incident runbook exist and have been rehearsed on testnet.
6. The deployer auction cost and the builder-fee behaviour on HIP-3 markets are read from the venue and recorded in `docs/GROUND_TRUTH.md` section 1.

**H4B: not a trading module.** Treat as an optional, counsel-reviewed brand programme (M6) only if the owner elects a fully disclosed launch; no hidden bundles, no wash volume, no undisclosed paid promotion.

## 4. Facts to verify before any capital (do not fill from memory)

| Fact | Where it stands |
|---|---|
| Live HIP-3 stake, lock period and post-halt hold | `[REPO-CITED]`, fetched 2026-11-17; re-read on the venue |
| HIP-3 deployer auction price, cadence and one-off costs | `[NOT ESTABLISHED]` |
| Whether builder fees stack on HIP-3 markets | `[NOT ESTABLISHED]` (`docs/INTAFACED_APEX.md` section 3) |
| Hyperliquid fee tiers, maker rebate thresholds, staking discounts | `[NOT ESTABLISHED]` in the repo beyond base tier (`docs/GROUND_TRUTH.md` sections 1.1 and 8); the earlier memo carries a ladder that must be re-checked |
| Whether the builder fee is charged on the maker side of a customer fill | Not in the locked spec; read from Hyperliquid's builder-code page |
| Binance, Bybit, OKX fee tiers | `[REPO-CITED]`, unverified (`apex/venue_profiles.py`) |
| Maker queue position and cancel priority at Tokyo latency | Not measured; `leadlag_mm` and the cancel-priority pricer are the instruments |
| `szDecimals` and the price-precision rule | `[NOT ESTABLISHED]`; delegate to the venue's own precision (`docs/GROUND_TRUTH.md` section 8) |

## 5. Decisions asked of the owner

No capital moves and no live order runs until each is given explicitly.

1. **H3A shadow:** approve the Tokyo server spend already described in `docs/AGENT_HANDOFF.md` Open Owner Decision 1, so `leadlag_mm`, `oracle_lead` and `maker_46_243` can record live for 7 to 14 days at zero capital.
2. **H3A live:** none requested. A later request needs a pass on the section 2.9 gate, a dedicated Plane 3 account, and a limit profile separate from the trend-and-carry book.
3. **H3B (own book):** confirm it stays behind the custody decision and counsel's answers on C1 to C3 and L1 and L6.
4. **H4A:** confirm DEFER, with the six revisit conditions in section 3.6.
5. **H4B:** confirm the disclosed-launch idea stays parked.

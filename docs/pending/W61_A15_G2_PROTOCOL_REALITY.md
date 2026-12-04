# W61 A15: G2 stream (d) "protocol reality" (cold roof of DeFi), event study protocol, pre-registration

- **Wave / track:** Wave 61 A15, Pure Lane A. Audit item D3b of `docs/pending/W61_RESEARCH_GAP_AUDIT.md` ("`data/llama` exists on the PC and
  could feed protocol revenue: the cheapest next step").
- **Status of this file:** committed **before** any real-data return is read. Sections 1-6 do not change after the run; results go in
  section 7 only. Before this file only a coverage count was taken (which token files exist and their date ranges; no price, no return).
- **Trigger is not new.** The rule is the one `docs/pending/ground_truth_g1_g2.md` section 3 (4) registered and
  `apex.ground_truth.thermal_and_onchain.score_g2_protocol_reality` implements (`defi_pump_min_pct = 0.15`, `defi_revenue_drop_max_pct =
  -0.25`). This file adds what that registration left open: the data, the hold, the book, the split and the clause list.
- **Proposed trials:** 1 (stream (d) was one of the 5 G2 trials `ground_truth_g1_g2.md` proposed; if that +6 was already merged, this adds 0).
  `REGISTRY_TRIALS` stays 320 here.
- **Code:** `apex/g2_protocol_reality_study.py`; tests `tests/test_g2_protocol_reality_study.py` (synthetic only).

## 1. Data (what exists, and what does not)

- **Fees and revenue:** `data/fees/fees/<SYM>.parquet` and `data/fees/revenue/<SYM>.parquet` (column `usd`, one row per UTC day), written by
  `apex/data/fees.py` from DefiLlama, summed by token symbol. `data/llama/` itself holds only TVL (`data/llama/tvl`, 298 tokens) and total
  stablecoin supply, **no fees or revenue**; the fee series the audit meant come from `data/fees`.
- **Prices, volume, funding:** `data/universe/<SYM>USDT.parquet` (Binance USDT-M perps, daily `close`, `qvol`, `funding`), 2022-01-01 to
  2026-09-30, the long record `apex.broad.load_universe` reads.
- **Coverage (count only, taken before this file):** 271 tokens with fees, 174 with revenue, 173 with both, **73** of those with a Binance
  perp in `data/universe`; 29 of the 73 also have TVL. **No FDV series exists** (`fdv_usd` needs circulating or maximum supply by day; the
  unlock schedules in `data/unlocks` are today's schedules, look-ahead for history). So `fdv_to_tvl` is not computed and is not part of the
  trigger (it never was: the scorer reports it, it does not gate on it).
- **Known flaws carried from HL_EDGE section 23 (clusters 153-157):** a protocol's history can be restated when its DefiLlama adapter
  changes, and tokens are matched by today's symbol. A pass must answer both before any forward step.

## 2. Signal (decision at the close of UTC day `t`)

Flows for day `d` are published after day `d`, so the decision at `t` uses flows through `t-1` only (one day late, as clusters 154-156):

```
fees_7d(t)   = sum fees[t-7 .. t-1]                 fees_30d_wk(t) = sum fees[t-30 .. t-1] x 7 / 30
rev_7d(t)    = sum rev[t-7 .. t-1]                  rev_30d_wk(t)  = sum rev[t-30 .. t-1] x 7 / 30
fee_chg(t)   = fees_7d / fees_30d_wk - 1            rev_chg(t)     = rev_7d / rev_30d_wk - 1
worst(t)     = min(fee_chg, rev_chg)                price_ret(t)   = P_t / P_{t-7} - 1
trigger(t)   = price_ret >= +0.15  and  worst <= -0.25  and  coin eligible(t)
```

Any missing day in either 30-day window, or a non-positive 30-day sum, means no signal (the scorer's `_strict_positive`). `eligible(t)` is
`apex.broad.eligible(P, Q, top=100)` (listed at least 60 days, top 100 by trailing 30-day median quote volume, known the day before), the
cluster 149/156 universe.

## 3. Trade and book

- **Event:** short the coin's perp at the close of `t`, hold `H = 7` days (exit at the close of `t+7`), hedged with an equal notional long in
  BTCUSDT (the claim is idiosyncratic: usage collapsing under a pumping price). One open event per coin; a trigger while the coin's event is
  open is ignored.
- **Book:** 10 slots, each event `1/10` of capital on each leg (`w_coin = -0.1`, `w_BTC = +0.1` per open event). Daily P&L and costs through
  `apex.hl_multi._net` unchanged: Binance taker 4.5 bp plus slippage by liquidity rank (2 bp top 20, 5 bp top 50, 10 bp otherwise) on every
  change of weight, funding as paid (`held x funding`, longs pay), returns close to close. Sharpe annualised `sqrt(365)` over every day of
  the window (flat days count as zero).
- **One day late:** the same weights one day later. **Double cost:** `cost_mult = 2`.

## 4. Split, controls, clauses

- **Development:** 2022-03-01 .. 2024-12-31 (`apex.hl_multi.DEV_START/DEV_END`). **Holdout:** 2025-01-01 .. 2026-09-30, locked; opened
  **once**, through `apex.validation.holdout.open_once("g2_protocol_reality", reports/g2_protocol_reality_holdouts_opened.txt)`, and only if
  every development clause passes. No data after 2026-09-30 exists in `data/universe`.
- **Disclosure, not a footnote.** The development window was already seen by cluster 156 `fee_growth` (a 28-day fee change less the
  price change, long the top, short the bottom: **-0.96 on development**), and this trigger sits in 156's **short** side (price up, fees
  down). 156's book lost on development, so the prior is against this rule. Its holdout was never opened (it failed development), so the
  2025-2026 holdout is unread for this family. A pass here would be a short-only, event-conditioned 7-day reading that 156's monthly
  long-short book could not see; it still has to pass the holdout.
- **Controls:** 200 random-date draws: each event moved to a uniformly random eligible date of the same coin in the same window, same hold,
  hedge, costs and funding; book Sharpe per draw.
- **Development clauses (all must hold):**
  1. Book Sharpe `>= 0.75` net.
  2. Book Sharpe `> 0` at double cost.
  3. Book Sharpe `> 0` one day late.
  4. Book Sharpe `>` the 95th percentile of the 200 random-date controls.
  5. At least 100 events (`PORTFOLIO_GATES`); fewer is `INSUFFICIENT_EVENTS`, a fail, holdout stays locked.
  6. PBO (CSCV, 16 blocks) over holds `{3, 7, 14}` days `< 0.5`; the verdict variant stays `H = 7`.
- **Holdout bar (if opened):** Sharpe `>= 0.50` net and `> 0` at double cost. DSR at the firm `REGISTRY_TRIALS` is reported with every
  number; promotion gates (DSR `> 0.90`) are not reachable by a development pass alone.

## 5. Causality proof

`prefix_sha256` over the signal inputs as known at each close (7-day price change, worst flow change), the trigger and the weights, through
a cut (2023-07-01), is unchanged when every price after the cut is mirrored about the cut's close (every later move changes sign) and every
flow after the cut is scaled x 0.3; the post-cut triggers change; a leaky negative control (the trigger fed the next 7 days' price change,
`P_{t+7} / P_t - 1`) changes its prefix hash.

*Amended before any real-data run (same PR): the first draft hashed only the event list and weights and rescaled prices; a leak then shows
only if an event happens to sit near the cut. Hashing the signal inputs makes the negative control bite every time. No rule, constant,
window or clause changed.*

## 6. Run

`python -m apex.g2_protocol_reality_study run --data-root C:/Users/User/apex-trading-system/data --reports C:/Users/User/apex-trading-system/reports`
writes `reports/g2_protocol_reality.json` (gitignored), the census first, then development, then (only on a full development pass) the
holdout.

## 7. Result (appended 2026-12-04, after the run; sections 1-6 committed at `0252a1be`, section 5 amended pre-run at `59f06989`)

Run from this branch on the PC data; report saved to the PC's `reports/g2_protocol_reality.json` (gitignored; sha256
`8a90b5fe144781fec6a7e3c5ac0ea3d5e8698f46e375e82de087c3e1c0b9dc96`). The development run was handed panels cut at 2024-12-31.

**Census.** 271 tokens with fees, 174 with revenue, 173 with both, **73** of those with a Binance perp, 29 also with TVL; **51** have at
least one complete 30-day fee and revenue window inside development. `data/llama` holds `tvl/` and `stable.parquet` only. Missing: FDV
history (so `fdv_to_tvl` is not computed; never part of the trigger) and any fee/revenue data under `data/llama` itself.

**Causality proof (cut 2023-07-01): passes.** `prefix_sha256` `a69c83dc5191771e...` equal after mirroring prices and scaling flows after the
cut; post-cut triggers changed; the leaky control (next 7 days' price change) changed its prefix.

**Development, 2022-03-01 .. 2024-12-31 (verdict hold 7 days, BTC-hedged, 10 slots, `hl_multi._net` costs):**

| measure | value | bar | clause |
|---|---|---|---|
| events (coins) | 134 (26); 38 / 37 / 59 by year | >= 100 | 5 pass |
| book Sharpe | **-0.67** (-7.3 %/yr, max DD 25.9 %) | >= 0.75 | 1 **fail** |
| double cost | -0.81 | > 0 | 2 fail |
| one day late | -0.33 | > 0 | 3 fail |
| 200 random-date controls | median -0.01, p95 +0.72 | Sharpe > p95 | 4 fail |
| PBO over holds 3 / 7 / 14 | 0.92 (Sharpes -0.52 / -0.67 / -0.53) | < 0.5 | 6 fail |
| per-event gross (hedged) | mean -121 bp, t -0.89, hit rate 60 % | information | |
| PSR / DSR at 320 trials | 0.12 / 0.00 | information | |

**Verdict: `g2_protocol_reality` FAILS development (clauses 1, 2, 3, 4, 6). The 2025-01-01 .. 2026-09-30 holdout stays locked and was not
opened** (`reports/g2_protocol_reality_holdouts_opened.txt` does not exist).

**How to read it.** The short wins 60 % of the time and still loses 121 bp an event on average: when a token's price runs while its fees
fall, the losers are the ones that keep running (squeeze tails), the same side cluster 156 lost on. The prior in section 4 held. The
inverse (long the pump) is not tested here: it would be a new registration, and it would be judged on the locked holdout only. With fees
and revenue in hand and no FDV, the remaining G2 streams need data APEX does not have (team/VC wallets, miner flows, mint flows, CEX
reserves: an indexer account, named in the audit as D3a).

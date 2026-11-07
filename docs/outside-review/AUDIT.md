# Independent challenge to Apex’s best result

Audit date: 7 November 2026. Read-only source: `apex-snapshot`, supplied as branch `feat/agent-desk`, commit `2064891`. All references below are relative to that snapshot. The audit scripts, raw public API responses and outputs are kept by us and available on request; they are not in this pull request.

## Verdict and an honest forward range

**There is a plausible funding-carry business here, but no evidence sufficient to underwrite a 100–120% annual return. The single biggest flaw is selecting and combining winners on repeatedly observed history, then presenting the resulting annualised return and gate pass as stronger evidence than that research process permits.** The documents often disclose this correctly; the headline language outruns those disclosures. This is not evidence of fabricated returns.

For a small account, with the stated exposures and normal venue operation, my provisional **planning assumptions** are **3–8% a year for `hl_core`, and 5–25% for the latest ordinary-exposure netted stack**. These are judgmental, conservative scenarios, **not estimated confidence intervals or independently established expected returns**. Zero or negative returns remain credible. A bad year of roughly −10% in core or −25% or worse in a stack is plausible; these are stress possibilities, not calculated percentiles, and venue failure can be much worse. There is insufficient evidence to narrow the uncertainty honestly.

How I arrive there: recent HYPE funding supports roughly 8–12% gross per dollar of hedge notional, before resizing, execution and financing. Core allocates only one third of total equity to that notional, so about 2–4 percentage points after ordinary costs. Giving its selected 10%-volatility carry sleeve a forward Sharpe of approximately 0–1 adds roughly 0–5 points to core at half allocation. For a stack, I give a full HYPE hedge roughly 6–10 points after costs, the **combined**, dependent carry/unlock research roughly 0–15 points, and the unvalidated fade no base-case credit. Additional financing/impact and adverse regimes can erase that. The rounded planning range is therefore far below the selected backtest. A particularly good year can exceed it.

There are three different meanings of “best,” which must not be conflated:

| Object | What the repository actually claims | What it establishes |
|---|---|---|
| `hl_core` | 12.9% CAGR, Sharpe 2.37, 658 daily observations, December 2024–September 2026 | Selected, short historical combination; paper starts 5 November |
| Latest named winner, `full_stack_90` | 108.2% annualised over about ten months; 60.8% with fade removed | Chosen **after** inspecting its holdout; no impact in this table |
| Largest stack scenario found | **128.8%**, 20% carry-volatility target plus half a unit of the 14-day unlock book; **115.8%** with carry impact at $100k | A parameter/capital scenario on seen dates, not the same book as `full_stack_90`, and not an achieved year |

Evidence: `docs/HL_EDGE.md:332`, `:358`, `:1473–1485`, `:1634–1644`; `apex/hl_scoreboard.py:27–28`. A premise we gave the auditor, that the repo contains no roughly-120% figure, was wrong: **121.8%, 125.8% and 128.8% are present** at `HL_EDGE.md:1481–1483`. I cannot establish what the person who quoted it meant, but there is a plausible numerical source. The higher-exposure scenarios need a separate forecast; I would not raise an underwriting assumption just because leverage raised the backtest.

## Findings ranked by impact on the earnings claim

### 1. Selection and reused holdouts invalidate the apparent strength of the result

This is the largest haircut, and it cannot be fixed by changing one fee parameter.

* `HL_EDGE.md:304` says all untouched periods had been used and no book passed. At `:313–315`, cluster 51 combines the **two best** books on already-seen dates. At `:350`, the author explicitly acknowledges selection. A fixed 50/50 weight is not an out-of-sample test when the ingredients were selected on those returns.
* Carry’s later seven-day staggering is chosen after viewing a weekday table (`:1016`). The subsequent 100-name, capped, netted, horizon and exposure variants repeatedly use overlapping 2025–2026 periods. A new signal name does not reset the information already learned from those periods.
* The final loader repair required a second holdout read (`:1623–1625`), and `full_stack_90` was explicitly added after seeing it beat the preselected blend (`:1644`). The correctly preselected blend shows **91.2%**, not 108.2%. Neither is independent evidence for a live return.
* The longer-history check is a useful antidote: the netted idea on Binance’s universe has 2022 −9.4%, 2026 +10.4% before compounding, overall Sharpe 1.34 and 17.58% drawdown (`:1564–1577`). This is not the exact Hyperliquid stack, but it makes extrapolating the favourable ten months particularly hard to defend.

**DSR accounting:** the current code does not secretly ignore 172 clusters: `apex/hl_edge.py:26` uses **170**, explicitly excluding unrun clusters 56 and 60. That is reasonable bookkeeping. The problem is that its trial variance is a fixed **0.0008019543379781862**, imported from the much earlier six-cluster multi-asset book (`apex/factors.py:116–119`), not estimated from the entire current search. Its expected-maximum formula assumes independent trials (`apex/backtest/metrics.py:56–67`). Dependence, multiple variants per cluster and adaptive reuse are not calibrated. Counting each correlated variant independently would also be wrong; the effective count is unknown.

Command: `.venv/bin/python audit_math.py` → `math.log`. Using the published rounded Sharpe 2.37 and DSR 0.94 at 53 trials to infer the moments correction, **the same result is approximately DSR 0.894 at 170 trials**, versus the 0.90 gate. With twice the assumed variance it is approximately **0.658**. These are sensitivity calculations, **not exact recomputation from core’s missing returns**. Rounding matters near the gate. The defensible conclusion is that “passes every gate” is a fragile historical label, not a robust present-day approval.

The 6,009 trades do not provide 6,009 independent observations: `hl_search3.py:72–80` adds the source sleeves’ counts, and `hl_edge.py:226` counts individual weight changes, including those outside the final combination’s restricted dates. DSR actually uses daily returns, which is better than treating every leg as independent, but common event exposure and serial dependence still need attention.

### 2. Much of the stack’s extra return is a thin, capacity-sensitive weekend bet

Removing the fade takes the latest named winner from **108.2% to 60.8%** (`HL_EDGE.md:1641`), and the highest scenario from **128.8% to 76.7%** (`:1482`). Those differences are compounded scenario differences, not additive independent alpha estimates.

The documented fade has only **43 weekends**, including **18 holdout weekends**; its event-level t-statistics are 2.73 overall and 2.39 on holdout. Removing its best three weekends reduces total return from 30.54% to 14.86% (`:680–700`). The related weeknight mechanism failed its holdout (`:743–749`). These are meaningful contrary observations, even though they do not prove the weekend effect is zero.

Size matters enormously. The repository’s own square-root-impact scenario takes `full_stack_w` from 82.0% before impact to **57.4% at $100k**, **15.0% at $1M**, and negative at $10M (`:1351–1363`). These are modelled costs, not measured historical fills. The later attractive $100k/$500k netted tables **explicitly omit fade impact** (`:1546`). A label such as “at $100k with impact” does not mean every sleeve’s impact was charged.

`apex/hl_xyz.py:175–193` uses a four-hour bar’s closing trade both for the signal and the assumed entry, with volume-rank slippage rather than executable quotes. It also requires a price at the future exit before admitting a trade. The author’s next-trade check preserved the holdout (`HL_EDGE.md:685`), so same-close execution is a concern, **not proof the whole fade is fictitious**. Only actual entry/exit liquidity at the traded weekend hours can resolve capacity. Friday depth snapshots cannot.

**A concrete execution red flag from raw candles:** in the independently reconstructed 97-market panel, the April 6, 2026 RIVN fade assigns 100% of equity to a market whose first four hours after entry traded only **$658.73**. A $10k order would be about **15 times** that recorded volume; a $100k order about **152 times**. On March 16 the RIVN weight is 31.24% with only **$166.46** in that bar. These candles do not measure resting depth or prove no fill was possible, and incomplete universe coverage can alter weights. They do show why flat few-basis-point fills cannot simply be assumed. Command: `.venv/bin/python replay_stats.py` → `replay_stats.log`; underlying trades and raw OHLCV are retained.

Independent public-data replay is recorded in `audit_fade.py`, `fade.log`, `fade_legs.csv` and `fade_weekends.csv`; its coverage and results are specified in the replay appendix below. It must not be mistaken for a reconstruction of missing delisted markets.

### 3. The strongest identifiable income source is real, but its rate has fallen

I fetched **16,846 hourly HYPE funding observations**, public HYPE spot and perp candles, and independently rebuilt the entry/exit signal and pre-margin P&L. I then compared with the snapshot’s margin-charged implementation. Command:

```sh
PYTHONDONTWRITEBYTECODE=1 NUMBA_CACHE_DIR="$PWD/numba_cache" \
PYTHONPATH=../../apex-snapshot .venv/bin/python audit_hype.py
```

Output in `hype.log`:

* December 12, 2024–September 30, 2026, 658 days: HYPE carry at the old 1.5x capital charge **12.548% CAGR**, Sharpe **7.546**, seven entry/exit changes, 41 modelled resizes, zero modelled liquidations.
* Portfolio-margin one-unit HYPE: **19.388% CAGR**, consistent with the documented **19.4% / 7.55** (`HL_EDGE.md:1439`). The independently rebuilt pre-margin stream differs by the source’s explicit margin fees, averaging **0.5875 percentage points a year** at the old capital charge. I did not independently validate that liquidation model.
* Latest complete-history windows to 7 November: gross hourly funding annualised **9.883% over 365 days**, **11.235% over 90 days**, **12.576% over 30 days**, **17.527% over seven days**. These are realised funding-rate averages, not forward locked rates.

![Observed HYPE funding rates](hype_funding.svg)

Thus there is no evidence here of an 8x/24x funding-units error driving the headline. The source correctly sums hourly funding. At 0.0000125 per hour, simple annual funding is 10.95%; compounding it hourly gives about 11.57%. Confusing those is nowhere near a 120% business.

`audit_bulk.py` also compares bulk funding divided by 365 with the raw hourly sums: 485 overlapping HYPE days, 392 agreeing within 1e−10. The six material early discrepancies are logged; the largest is December 9, 2024, 0.0013934 of notional. The last ten overlap days agree at displayed precision. This supports the **unit conversion**, not a claim that both feeds are identical everywhere. HYPE carry itself uses the hourly file.

For core, changing the HYPE sleeve from the full-history income regime to approximately today’s longer-window regime removes roughly **three percentage points of annual income at total-book level**, before any haircut to the carry sleeve. The document’s own later-start test falls from 12.9% to **7.2%** when starting April 2025 (`HL_EDGE.md:344`).

### 4. Unlock “holdouts” are not point-in-time data; forward scoring also needs an audit trail

`apex/data/unlocks.py:1–4` explicitly says these are today’s schedules, with later revisions shown retrospectively. `apex/hl_size.py:100–104` reads the future scheduled cumulative supply. Reading a **historically published** future schedule is legitimate; using the currently revised version for past decisions is not a point-in-time test. Ticker matching and choosing among today’s available schedules add further selection risk.

The repository’s backward-looking unlock alternative retained Sharpe 1.04 on Binance holdout (`HL_EDGE.md:1459`, `:1491`). That is encouraging but does **not** eliminate revised-history risk: historical realised unlock totals were themselves loaded from today’s dataset. It also does not reproduce the latest 90-day Hyperliquid stack.

The proposed remedy—forward paper—needs care. `apex/fund/hl_shadow.py:451–470` reloads schedules, reconstructs past positions and overwrites the entire `pm_core_90`/blend daily file. The final stack wrapper **does** preserve previously scored days (`apex/fund/xyz_shadow.py:114–123`), so I am not claiming it rewrites every past stack return. But a newly scored day may be based on a newly reconstructed prior-day position instead of an archived, committed position; standalone sleeve history is mutable. A timestamped schedule archive and positions committed before each earning interval are necessary to establish a genuinely prospective test.

The stack starts November 7; core starts November 5 (`fund/hl_shadow.py:34,59`). At the audit date neither has meaningful forward evidence, much less the 12/26-week registered verdict.

### 5. Costs omit part of the trading implicit in constant weights; delisting handling reads the future

This is a demonstrated accounting limitation, although I cannot quantify its full-book effect without the missing position panel.

`apex/hl_edge.py:220–224` and `apex/hl_angles.py:69–73` calculate daily P&L from yesterday’s weights but costs from `abs(w[t]−w[t−1])`. Constant equity weights generally require trading even when their target values do not change. After prices move, yesterday’s **units** no longer represent yesterday’s weights. An exact ledger should price the necessary unit trades, or hold units fixed and let the weights drift.

Command: `audit_mechanics.py` (same environment as above) → `mechanics.log`. A 50%-long/50%-short book with both prices up 10% has unchanged equity and unchanged target weights. Source-style turnover is **zero**; actual resizing turnover is **10% of equity**, costing **0.65 bp** at 6.5 bp a side. This proves the mechanism, not the strategy’s aggregate annual drag. `portfolio.py:95–101` additionally multiplies an already-net return stream by a changing volatility scale without separately charging trades needed to change that scale in the original core pipeline.

On actual HYPE data, an approximate daily constant-notional resize costs **1.524% annually** at the old capital charge, versus the **0.588%** sparse resize charges already in the model. Replacing the latter with the former reduces that sleeve’s CAGR from **12.55% to 11.50%**: roughly half a percentage point of core return. This approximation omits equity-compounding feedback and must not be promoted to an exact corrected core CAGR. It indicates a real but much smaller problem than the selection haircut.

There is also literal future-data use: `hl_edge.py:218` and `hl_angles.py:61` remove a position when the **next day’s** price will be missing. The synthetic replay changes only prices from February 20 onward and changes P&L on **February 19 by −0.000157587**, proving anticipatory closing. Actual delistings can be announced in advance, but the code has no announcement-time dataset and treats outages the same way. Impact and direction on the real full-book result remain unmeasured.

### 6. Margin checks and tiny historical drawdowns are not loss guarantees

The hedge margin model (`apex/hl_search2.py:223–253`) uses daily highs/lows, assumed 25% reset steps and a fixed 5% liquidation charge. It does not replay an account’s changing collateral, every hourly cash flow, mark prices, cross-market losses, liquidation order or execution during stress. Stack capacity uses today’s leverage limits and an assumed half-initial maintenance requirement (`apex/hl_hold.py:25–28,50–68`), without size tiers or an intraday combined account replay.

The actual venue specifies mark-based liquidation and portfolio-level constraints. Portfolio margin is a real feature and includes HIP-3; I do **not** dismiss stacking as inherently impossible. But its borrow/supply caps can cause fallback, and the official carry example charges interest on initial margin. `hl_pm.py:42` charges borrowing only above one hedge unit, so its one-unit hedge by itself does not charge that initial-margin borrowing. The stack deducts a fixed 1.25% annual reserve charge (`hl_xyz.py:482–484`); whether this is enough for the full account is not established.

The 5–9% recorded stack drawdowns are especially unreliable because fade P&L is booked entirely on exit day (`hl_xyz.py:147–153,192`), hiding adverse intratrade marks. The repository’s own 5%-position-cap shock loses **15%** if one short rises 300%, and about **25%** for five shorts rising 100% (`HL_EDGE.md:1451`, `:1485`). A 25% stop does not bound losses through a gap or a venue outage.

Paper fills are not independent validation of execution: `live/stack_exec.py:65–88` accrues current funding approximately across elapsed hours, and fills use flat costs. Core’s older paper runner omits funding, as the document explicitly admits (`HL_EDGE.md:757`). The scored research records, the paper-order runner, and cash-realised returns are different measurements.

## External checks

Public API downloads used only `https://api.hyperliquid.xyz/info` and the documented public bulk-funding endpoint. No credentials, orders, account changes, contacts or pushes were used.

Official [fees](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees) confirm the baseline 4.5 bp perp and 7 bp spot taker assumptions. HIP-3 fees depend on growth mode and deployer settings; applying today’s status historically remains an assumption. Official [funding](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/funding) confirms hourly settlement and payment based on position size times oracle price. Official [portfolio margin](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/portfolio-margin) confirms collateral offsets, HYPE’s 0.65 LTV, borrowing constraints and interest on the initial-margin loan. Official [liquidations](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/liquidations) describes mark-based maintenance and backstop processes. These checks support the structural issues above; current documentation is not a historical fee/parameter archive.

## What would change my verdict

The useful next contribution is **one frozen, independently reconciled forward ledger**, not more strategy variants: timestamped input snapshots and unit positions before earning returns; every actual funding payment, borrow charge and executable entry/exit cost; one preselected core and one preselected stack. Score the already registered 12/26-week rules, retain failed books, and separately report the same-book comparison with the fade disabled. Preserve those dates from further rule selection. A small-account executable fade record and sustained net carry/unlock returns would justify raising the forecast; another in-sample winner would not.

## Reproducibility and limits

The snapshot is only about 3.6 MB and contains no original parquet return/price panels. Therefore **I did not independently reproduce full `hl_core`, the Binance-selected carry sleeve, or any full stack CAGR/Sharpe from raw data**. I reconstructed HYPE and the available fade slice, inspected the full return path in source, reproduced the accounting failure mechanisms and recalibrated the published DSR approximately. I did not recover the original complete Binance funding/universe dataset, a point-in-time unlock archive, historical delisted builder markets, historical L2 liquidity, account margin state, or audited realised fills. I cannot verify the claimed pre-registration timing from a source snapshot alone, nor independently authenticate the supplied commit identity without repository history.

Scripts are local and reproducible with Python 3.12, `PYTHONPATH=../../apex-snapshot`, `PYTHONDONTWRITEBYTECODE=1` and `NUMBA_CACHE_DIR=$PWD/numba_cache`. Dependencies were installed with `uv pip install --only-binary :all:`; installed versions are recorded in `environment.txt`. The scripts import source functions only for explicit comparison and identified synthetic probes. Independently written arithmetic is labelled separately. No source file was edited.

For the source-only findings, `.venv/bin/python collect_evidence.py > source_evidence.txt` captures the exact numbered code excerpts. Its outputs include `tradable = P.shift(-1).notna()`, `change = w.diff().abs().fillna(0.0)`, `return r * lev`, the constant trial variance, the schedule-reload/whole-file-write path, and the stack’s append-only protection. `audit_math.py`, `audit_mechanics.py`, `audit_hype.py` and `audit_bulk.py` produce the numerical outputs quoted above. Raw API responses are retained under `raw/`; `fetch_audit.py` and `repair_candles.py` document their requests. The initial incomplete fade run is retained separately as `fade_subset.log`; it is **not** the final coverage result.

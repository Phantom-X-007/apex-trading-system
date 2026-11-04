# APEX Fund: research and plan (2026-11-04)

The brief: a bot structured like a hedge fund, with different agents and decisions, as advanced and up to date as possible.

No one can honestly claim "the smartest bot ever", because almost nobody publishes audited live records to compare with.
What can be built is a system whose every return stream has to prove itself, net of real costs, before it gets capital.

## 1. What the research says

| Finding | Source | Quality | What it changes here |
|---|---|---|---|
| The challenge "is not simply to build larger groups of trading agents, but to connect decisions to execution and test them". Signal discovery is nearly universal; integration with portfolio, execution and risk is rare. Results get worse in live tests | [Agentic Quantitative Trading survey, Sep 2026](https://arxiv.org/abs/2608.31041) | Survey | Build the whole chain, not more signal agents |
| "No general AI architecture" is shown to deliver persistent, capacity-aware net alpha in public evidence. Few audited live records | [AI in Equity and Crypto Markets review, Sep 2026](https://arxiv.org/abs/2609.04917) | Critical review | Any agent's value is unproven until scored forward |
| LLM backtests leak memorised outcomes. Forward collection at the edge of time avoids this | [DatedGPT](https://arxiv.org/abs/2603.11838), [FinCAD](https://arxiv.org/abs/2605.24564), the survey's Profit Mirage entry | Preprints, abstracts read | LLM agents are never backtested here, only scored forward |
| Live contest, six LLMs, two weeks: four lost money, win rates 25-30 %, "over-traded and took quick, tiny gains that fees erased". The founder said LLMs "don't really handle numerical time series data very well" | [Alpha Arena season 1](https://protos.com/llm-crypto-trading-contest-finds-llms-cant-trade-crypto) | Press, small sample | LLMs do not time trades or size positions |
| Giving analysts narrow tasks and pre-computed features beat raw data (median Sharpe 0.90 vs 0.63 at 50 stocks). Removing the technical analyst hurt most; removing others often helped | [Toward Expert Investment Teams, TOPIX 100, 2023-25](https://arxiv.org/html/2602.23330v1) | Preprint, one market | Narrow roles, computed inputs, each role scored alone |
| An LLM that searched the web daily picked Russell 1000 winners, forward from Apr 2025: top-20 Sharpe 2.43, alpha t = 2.46. Bottom-ranked names showed nothing; alpha fell quickly beyond the top tier | [Agentic AI Nowcasting](https://arxiv.org/abs/2601.11958) | Preprint, about 9 months | Best evidence for an LLM role: long-only event research with search. Weak t, short window |
| Sentiment did not add out-of-sample Bitcoin forecasting power, and prices appear to drive crypto news more than the reverse | [Search results: ChatGPT sentiment, Eur. J. Finance 2026](https://scholarx.skku.edu/item/06dca7e9-9021-4c5a-bc73-ae0f71a48bd8) | Mixed, partly unverified | Do not expect crypto news sentiment to be an edge |
| Crypto cross-sectional momentum is about the size of costs; one replication finds market-neutral Sharpe 0.54 | [Arefev](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=7404139), [Castellanos Macias](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=7085378) (search snippets; pages blocked) | Unreviewed | Matches our result. Do not expect crypto alone to carry the fund |
| Crypto carry "has compressed sharply since 2024" | [Coming of Age](https://arxiv.org/abs/2510.14435) | Preprint | Matches our result |
| Published crypto results of Sharpe 2.41 fall apart when read closely: monthly grid search, survivorship not addressed, figures that do not reconcile | [Adaptive trend paper](https://arxiv.org/abs/2602.11708) | Our reading | Headline Sharpes are not targets |
| Pod shops split capital into teams with risk budgets, independent risk staff and hard drawdown cuts (widely reported: de-risk near 5 %, wind down at 7.5-10 %). Exact rules are not public | [Pod risk overview](https://youngandcalculated.substack.com/p/risk-management-inside-a-pod-how) | Secondary, unsourced numbers | Use the structure. Our thresholds are our own |
| Man Group's alternative: systematic and discretionary in one book, one risk view of all positions, combined "not by forcing the teams together, but by combining their distinct outputs intelligently" | [HedgeNordic, Jun 2026](https://hedgenordic.com/2026/06/man-group-the-pod-shop-model-isnt-the-only-way/) | Press, manager's view | One central book, netted across pods |

Not found: any independent net-of-cost study of copying Hyperliquid leaderboard wallets. One informal sample found about 14 % of 1,000 traders profitable.

## 2. The finding that matters most: the only passing book may now have a venue

APEX's only book to pass every gate is the cross-asset one (trend + cross-sectional momentum + risk premia, Sharpe 1.00 at 6 % vol on futures). It has been stuck with no allowed venue.

Hyperliquid now hosts `xyz` (trade[XYZ]) perps on traditional markets. Live data on 2026-11-04:

| Perp | 24 h volume | Open interest | Impact spread | Funding, last 90 d | Listed |
|---|---|---|---|---|---|
| SP500 | $563 M | $394 M | 0.7 bp | +1.6 %/yr | 2026-03 |
| XYZ100 | $473 M | $294 M | 0.4 bp | +4.5 %/yr | 2025-10 |
| CL (WTI) | $459 M | $261 M | 1.5 bp | -16.2 %/yr | 2026-01 |
| SILVER | $242 M | $235 M | 0.2 bp | +7.4 %/yr | 2025-12 |
| GOLD | $82 M | $325 M | 0.3 bp | +6.2 %/yr | 2025-12 |
| EUR, JPY | $3-6 M | $28-39 M | 1.7-2.5 bp | about 0 | 2025-12 |
| COPPER, NATGAS, EWJ, TLT | $1-9 M | $1-14 M | 1.6-39 bp | +6 to +36 %/yr | 2026 |

Fees: 0.9 bp taker on growth-mode markets and 9 bp standard ([docs](https://docs.trade.xyz/perp-mechanics/fees)); GOLD has no growth mode. BTC and ETH on native Hyperliquid pay 4.5 bp.

Reasons for caution:
- **Less breadth:** 13 of the book's 30 markets map across. There is nothing for credit, REITs, grains or mid-curve rates, and only a thin TLT.
- **No yield on cash:** USDC margin earns nothing here, against T-bills in the futures backtest.
- **Dividends:** index perps do not pay them, and longs pay funding.
- **Sub-venue risk:** XYZ runs the oracle and has no vault backstop, so auto-deleveraging is expected in stress ([docs](https://docs.trade.xyz/trading/liquidations-and-auto-deleveraging)). Some markets close at weekends, with discovery bounds.
- **Short history:** one year at most, so the long test has to use ETFs as proxies.
- **Permission:** whether you may trade these contracts where you live is for you to check.

Binance also lists traditional-market perps, but `fapi.binance.com` times out from this machine, so that was not checked.

## 3. Pre-registered test: trial cluster 33 (fixed before any result was seen)

`python -m apex.perp_book`. One book, one set of rules, the parameters already in use:

- **Universe (ETF proxy -> perp):** SPY->SP500, QQQ->XYZ100, EWJ->EWJ, TLT->TLT, GLD->GOLD, SLV->SILVER, CPER->COPPER, USO->CL, UNG->NATGAS, FXE->EUR, FXY->JPY (inverted: the perp is USD/JPY), BTCUSDT->BTC, ETHUSDT->ETH.
- **Sleeves:** `trend_vt` (21/63/252), `xs_mom`, `risk_prem`; causal risk parity; 6 % vol target; 2007 to 2026.
- **Costs per side:** taker fee + half today's impact spread + 2 bp slippage.
- **Funding:** each market's mean rate since listing, signed (longs pay, shorts receive). FXY's sign is flipped.
- **Dividends:** a fixed drag removes what ETF total returns include and the perp does not (SPY 1.5, QQQ 0.7, EWJ 2.0, TLT 3.5 %/yr, applied to net exposure).
- **Cash:** earns zero.
- **Pass:** all of `PORTFOLIO_GATES` (PF > 1.2, PSR > 0.95, DSR > 0.90, bootstrap 95 % drawdown < 25 %, 100+ trades), with DSR using the book family's 7 trials.
- **Also reported, not used to pass:** DSR at the firm-wide 33 clusters; stress with every non-FX market paying 5.48 %/yr (the rate many sit at) and standard 9 bp fees; the book without thin TLT; and each perp's measured tracking against its ETF since listing.

**Fund combination (cluster 34):** the macro book and the crypto book, causal risk parity, on their 2022-26 overlap. Reported with its correlation. The crypto stream comes from the fixed 30 coins, so it is flattered by survivorship, and this is stated with the result.

**Rule:** if the macro book fails, it goes to shadow only and the fund stays crypto-only. Nothing gets capital on proxies alone: passing earns a forward paper run on the real perps with real funding.

### Results (2026-11-04, `python -m apex.perp_book`)

| Book at 6 % vol, 2007-2026 | Sharpe | CAGR | Max DD | Bootstrap 95 % DD | DSR (7 trials) | DSR (33) | Verdict |
|---|---|---|---|---|---|---|---|
| **Base** | 0.62 | 4.6 % | 10.9 % | 25.9 % | 0.49 | 0.06 | **fail** (DSR, drawdown) |
| Stress: 5.48 % funding, 9 bp fees | 0.42 | 3.0 % | 13.8 % | 32.0 % | 0.16 | 0.01 | fail |
| Without TLT | 0.74 | 5.7 % | 9.8 % | 23.4 % | 0.71 | 0.16 | fail (DSR) |

Base by period: 0.46 (2008-16), 0.95 (2017-21), 0.67 (2022-26). For comparison, the full 30-market book scored 1.00 on futures with T-bills on cash.

Tracking since listing: weekly correlation with the ETF is 0.95-0.99 on every market, so the proxies follow the right moves, but the perps cost more than the ETFs. Net of funding they fell short by 0.8 %/yr (SP500), 4.2 (XYZ100), 7.8 (GOLD), 10.8 (SILVER), 20.4 (CL), 25.6 (TLT, six weeks), with most t-stats under 2.

**Cluster 34:** macro and crypto, 2022-01 to 2026-10, correlation 0.06. Macro 0.69, crypto 1.00 (flattered by survivorship; 0.77 on the survivorship-free test), combined 1.06 with a 13.4 % max drawdown. Real diversification, on a part that has not passed.

**Applying the rule:** macro goes to shadow, forward-scored on the real perps with real funding. It gets no capital. The fund stays crypto-only. Its zero yield on cash and funding are large drags, and neither can be tuned away after the fact.

## 3b. Pre-registered test: trial cluster 35, pod drawdown cuts (fixed before any result was seen)

`python -m apex.fund.allocator`. Each sleeve is a pod. Its drawdown is measured on its own running P&L, in units of its trailing 252-day annual vol, using information up to the previous day. At 1.0 x vol its risk is halved; at 1.5 x it goes to zero. The pod's P&L keeps running virtually, and full risk returns when its drawdown is back under 0.5 x. Run on the three crypto sleeves and on the three macro sleeves.

**Adopt only if**, in both groups, Sharpe is higher and max drawdown lower than the same book with no rule, after 13 bp a round trip on the risk changes (charged as 6.5 bp per side on the gross notional moved). Otherwise the rule only logs what it would have done.

### Result (2026-11-04): not adopted

| Group | Sharpe, no rule -> rule | Max DD, no rule -> rule |
|---|---|---|
| Crypto sleeves (10 % vol, 365-day basis) | 1.27 -> 1.38 | 14.3 % -> 13.0 % |
| Macro sleeves (6 % vol) | 0.62 -> 0.55 | 10.9 % -> 15.6 % |

It needed to improve both groups and did not. It logs each cycle and takes no action. Crypto's 1.27 is on a different basis from the 0.77-1.00 quoted elsewhere (vol-targeted, 365 days), so use it only to compare with and without the rule.

## 4. The fund

Code holds authority. LLMs research, argue and explain, and each is scored alone.

| Seat | Is | Decides | Scored by |
|---|---|---|---|
| **Pods** (crypto, macro) | Code | Their own target weights | Forward P&L net of costs |
| **Shadow pods** (Throne strategies, others) | Code | Nothing, no capital | Forward P&L |
| **Research analysts** (macro, event, positioning, technical) | LLM with narrow tasks and computed inputs | Nothing; log dated calls | Per-role forward score, plus scoring without that role |
| **Bull and bear** | LLM | Nothing; argue a case against each pod | Same |
| **CIO / allocator** | Code | Risk budget per pod. The drawdown rule only logs (cluster 35) | Cluster 35 |
| **Portfolio constructor** | Code | Nets pods into one book, so offsetting trades are not paid for twice | Gross before and after netting |
| **Risk officer** | Code | Veto and limits: market, sub-venue, gross, liquidity, data age | Reasons logged in the trace |
| **Execution trader** | Code | Paper or testnet orders from approved decisions. Working orders is not built | Not yet measured |
| **Operations** | Code | Reconciliation, hash-chained trace, alarms | Coverage |
| **Chief of staff** | LLM | Nothing; daily memo from the trace | Read by you |

LLMs never time entries, set sizes or reach orders. An analyst earns a route to influence only by passing its forward test (cluster 31 rules), and that change needs your decision.

## 5. Build status (2026-11-04)

Done unless marked. Execution trader: only the Executioner, trading at taker prices; working orders and measured costs are **not built**. Claude and Grok clients: tested with fakes only, **never called for real**.

Original order:

1. Run cluster 33 and 34. Report whichever way they fall.
2. `apex/fund`: pods, allocator, constructor, wider risk checks, and a separate paper account marking real `xyz` and crypto prices with real funding. The running 12-week crypto paper book stays untouched.
3. The agent committee: role prompts, computed inputs, per-role scorecards. It needs a key to run; Claude and Grok are both wired, and it stays idle without a key.
4. Status view, tick script, installer, tests, docs, registry.

## 6. What stays true

There is no mainnet code path. Going live needs a book that passes gates net of real venue costs, forward evidence, a new mainnet venue class and your decision.
An always-on host remains the biggest practical gap: the paper book has run only 14 % of its hourly cycles.

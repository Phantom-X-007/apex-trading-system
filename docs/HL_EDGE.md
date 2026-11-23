# Hyperliquid edge search

Owner, 2026-11-04: build the best Hyperliquid system, find the edge, a new strategy is fine.

The question here is what Hyperliquid has that other venues do not. Everything earlier in APEX reused ideas from Binance data. These tests use only features of this venue.

## 1. What is different about this venue

| Feature | Why it could be an edge | Source |
|---|---|---|
| Funding is pinned to 0.01 % per 8 h (about 11 %/yr) whenever the premium is inside a band | Shorts are paid a fixed rate in calm markets, and spot sits on the same venue. USDC cash earns zero | [Funding docs](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/funding) |
| HLP, the protocol market-making vault, publishes its net position per coin every day | A view of the house's inventory. No study found that tests it | `d2v1fiwobg9w6.cloudfront.net/hlp_positions`, 2023-06-13 to 2026-04-03 |
| Every wallet's fills, positions and PnL are public; losers stay listed | Skill can be measured directly. 48,508 wallets listed, 17,759 of them near zero | `stats-data.hyperliquid.xyz/Mainnet/leaderboard` |
| Every vault's history is public, including 9,478 listed vaults with closed ones | Can test whether past winners keep winning, without losers vanishing | `stats-data.hyperliquid.xyz/Mainnet/vaults` |
| Funding here can differ from Binance | A gap says this venue's traders are more crowded than the wider market | bulk funding against `data/funding` |

Dropped before testing:

- **Weekend gaps on stock perps.** [0xResearch](https://blockworks-research.beehiiv.com/p/when-markets-sleep) measured 23 markets over 146 weekend samples. The pre-open price beat Friday's close 50.7 % of the time, with a 0.4 bp median improvement. It did not test drift or reversal, so this is a judgement, not a result.
- **Wallet copying as an accepted fact.** The sources claiming it works are vendors. The one [independent project](https://github.com/dyc-code/hyperliquid-copytrading-research) found its selection rule trailed the plain leaderboard in the 3 comparable windows, without costs. So it gets tested, with a control.

One research finding to use later: visible protocol TWAPs had lower execution costs and smaller permanent impact than comparable hidden orders ([Barone and Lillo 2026](https://arxiv.org/pdf/2606.15715)). That is about execution for size, not a return source.

Gaps in what is known: the real size and rules of portfolio margin are unconfirmed, so cluster 37 assumes none.

## 2. Pre-registered tests (fixed before any result was seen)

Common rules:

- Firm-wide trial count is 40 after these four clusters. DSR uses it.
- Costs: perp taker 4.5 bp plus slippage of 2 bp on the 10 largest coins by trailing volume and 6 bp on the rest; spot taker 7 bp plus 2 bp. Funding is charged as paid. Cash earns zero. Double-cost stress is reported.
- Gates: `PORTFOLIO_GATES` (PF > 1.2, PSR > 0.95, DSR > 0.90, bootstrap 95 % drawdown < 25 %, 100+ trades).
- Passing earns a forward paper run, not capital.

### Cluster 37: floor carry

Long spot and short perp on the same venue, BTC, ETH, SOL, HYPE and ZEC (the coins whose spot pair did over $5M a day on 2026-11-04, excluding XMR1, whose backing I could not confirm). Period: from each spot pair's first candle to now, no split, because there is nothing to tune.

- Enter a coin when trailing 7-day funding is at least 5.5 %/yr, half the floor. Exit below 0. Checked daily at the UTC close, using data through the prior hour.
- Equal notional across coins. Capital is 1.5 per unit of notional (1 spot, 0.5 perp margin, no portfolio margin).
- Return is spot return minus perp return plus funding, so basis moves are included.
- Also reported, not gated: how often each coin's funding sat at the floor since 2023.

Not in the data and not priced: failure of the Unit bridge behind UBTC, UETH and USOL, auto-deleveraging, and liquidation of the short if margin is not topped up.

### Cluster 38: venue-native signals

Universe at each date: the 50 largest perps by trailing 30-day volume on this venue, at least $1M a day, delisted coins included. Long the top third, short the bottom third, volatility-normalised, book at 10 % vol.

Development 2023-06-13 to 2025-06-30. **Locked holdout 2025-07-01 to 2026-04-03**, opened once, only for what passes development at Sharpe > 0.75 net with positive stress Sharpe.

| Signal | Definition | Rebalance |
|---|---|---|
| `hlp_follow` | Long where HLP's 3-day mean net position, over the coin's 30-day mean daily volume, is highest | daily |
| `hlp_fade` | The opposite sign of `hlp_follow`. Both signs are declared because the sign is a real open question | daily |
| `attention_fade` | Short where 7-day volume over 30-day volume is highest | Monday |
| `venue_spread` | Short where 7-day funding here minus 7-day Binance funding is highest, on coins with both | Monday |
| `native_carry` | Short where 7-day funding here is highest: the funded book's carry leg on this venue's own data. A benchmark | Monday |

Positions are taken at the close of the signal day. A one-day-later entry is reported as stress, and a signal that only works without that lag fails.

### Cluster 39: wallet skill

Selection date t0 = 2026-04-15, because hourly candles start about 2026-04-09. Everything used to select is from before t0.

- Sample: 2,000 wallets at random (seed 37) with lifetime volume of at least $1M. Eligible: account value at t0 of at least $25k, 180+ days of history before t0, 20+ PnL points.
- Skill: pre-t0 PnL change mean over its standard deviation, times the square root of the count.
- Persistence: rank correlation of skill with post-t0 PnL over t0 account value, for all eligible wallets.
- Cohorts: `smart` the top 100 by skill, `dumb` the bottom 100, `control` 100 at random. Wallets whose fills do not reach back to t0 are skipped for the next in rank, so very high frequency wallets drop out.
- Book: each coin's cohort net position over account value at t0, clipped to +/-3 per wallet, averaged. Daily at 00:00 UTC, using the position at 23:00. Long top third, short bottom third across the crypto book's fixed coins, volatility-normalised, 10 % vol.
- Variants: `follow_smart`, `fade_dumb`, `follow_control`.

Seven months cannot pass DSR, so the outcome is at most a forward test. CANDIDATE needs net Sharpe above 1, a t-stat of at least 2, positive one-day-lag stress, and a beat over `follow_control`.

Remaining bias: the sample is who is listed today. Near-zero wallets are listed, so this looks small, but I cannot prove nothing is dropped.

### Cluster 40: vault selection

Monthly from 2024-01 to now. Eligible: created 180+ days earlier, account value of at least $100k at selection, closed-later vaults included, HLP's child vaults excluded. Vaults that never reached $1,000 of absolute PnL in the list are skipped to keep this within rate limits, as they cannot reach the $100k bar with meaningful activity.

- Rank by the prior 180 days' return over volatility. Hold the top 5 equally for one month.
- Deduct a 10 % leader share from gains. A closed vault returns what it had made up to its last point.
- Compare with holding HLP and with an equal weight of all eligible vaults.
- Histories have about 100 points each, so measured volatility is understated. This is reported beside the result.

## 3. Corrections made after the first development run, before the holdout was opened

The first run of cluster 38 showed `venue_spread` at Sharpe 1.31. Checking it found two faults, both fixed and neither a change of rule:

- Spot pairs from the stats files took up to 8 universe slots a day. The registered universe is perps.
- The Binance side used `data/funding`, a fixed list of 30 surviving coins. It now uses `data/universe`, which has 900 Binance perps including delisted ones. That file was named wrongly in the table above.

Also, `sum_funding` in the bulk files is an annualised rate, found before any test ran. It is divided by 365.

### Cluster 38 development result: no signal passes, holdout stays locked

Corrected run, net, 10 % vol: `venue_spread` 0.60, `native_carry` 0.29, `hlp_follow` 0.12, `hlp_fade` -0.85, `attention_fade` -1.71. The bar to open the holdout was 0.75. The faulty 30-coin run's 1.31 was largely survivorship.

### Cluster 41: two follow-ups, registered after seeing cluster 38

Chosen because of cluster 38's results, so development is contaminated and only the locked holdout can judge them. Firm-wide trial count becomes 41. Both must still show Sharpe > 0.75 on development to open it, and the holdout is opened once for both, or not at all if neither qualifies.

- `venue_spread_liquid`: `venue_spread` with the universe cut to the 20 largest perps by trailing 30-day volume on each date.
- `hlp_slow`: `hlp_follow` with a 7-day mean position, rebalanced on Mondays.

No other variant of either signal will be tried.

## 4. Fault found by a random-signal control, and results so far

A random signal through the book scored Sharpe +0.68. Percentile cut-offs gave 17 longs and 16 shorts at 50 coins, and one long and no short at 2, a hidden net long in a bull market. Now each side has the same count, the book is flat under 15 coins, and every run prints the random-signal control. Random signals now score below zero, as costs should make them (weekly -0.43, daily -3.61). The crypto book's benchmark is not hurt by this: 0.78 as tested, 0.82 balanced.

Cluster 38 after the fix, development: `venue_spread` 0.33, `native_carry` 0.07, `hlp_follow` -0.28, `hlp_fade` -1.41, `attention_fade` -2.18. None reaches 0.75. **Fails.**

Cluster 41, one look at the holdout: `hlp_slow` 0.86 on development, **0.06 on the holdout**. Without BTC -0.62. `venue_spread_liquid` -0.57 and -2.59. **Fails.** HLP's position is not a tradable edge, and no further variant will be tried.

### Cluster 42: the crypto book on this venue's own data (registered before running)

`native_carry` scored 0.07 here against 0.76 for the same idea on Binance. The paper book takes its carry signal from Hyperliquid funding, so it may be running a weaker book than the one tested. Firm-wide trial count becomes 42. Same universe, costs, dates and bar as cluster 38; the holdout opens once, for the one book below that clears the bar.

- `binance_carry`: rank by Binance's 7-day funding, trade and pay funding here.
- `native_mom`: 28-day momentum skipping the last day, Mondays.
- `native_trend`: the crypto book's trend sleeve (sign of 20, 60 and 120-day trend), daily.
- `book_native`: risk parity of `native_carry`, `native_mom`, `native_trend`, 10 % vol. What the paper book runs today.
- `book_hybrid`: the same with `binance_carry` in place of `native_carry`.

Only the two books are candidates for the holdout, `book_hybrid` first. If neither clears 0.75 the holdout stays shut.

### Cluster 42 result: the hybrid book fails; one lead survives

Development, then the single holdout look. `book_hybrid` 1.70 then **0.43**, DSR 0.25: fails. Its development figure was inflated: `native_trend`'s 0.95 came from 2023, when as few as 2 coins were eligible, and is 0.06 from 2024. `native_mom` 0.08 then -0.63.

`binance_carry` 1.25 from 2024, then 0.69 (t 0.6, double cost 0.37). Audit on development data: date alignment exact, smooth decay with entry delay, positive on all seven rebalance weekdays, 1.31 with the 3 best and 3 worst coins removed, about 2 standard deviations above random signals. The holdout is not spotless for this signal, because the Binance `xs_carry` tests in `apex/broad.py` covered those dates.

### Cluster 43: `binance_carry` on untouched dates (registered before running)

2026-04-04 to 2026-09-30, the end of the Binance file. Firm-wide trial count 43. No Hyperliquid test has used these dates. Same signal, costs and book, except that the bulk files have ended, so: the universe comes from candle volume (top 50, at least $0.5M a day, since the stats files count about 1.9 times candle volume), and funding is left out because the book has a similar count each side. It added about 1.2 %/yr on development data, so leaving it out should understate the result slightly.

It continues as a lead if net Sharpe is above 0 and double-cost Sharpe is above 0. It does not gain capital either way.

### Cluster 37 result: fails as registered, on bad prints

Sharpe -0.34 from the rule as written. BTC's worst hedged day was -99.63 %: UBTC spot "closed" at $6,969,696 on zero volume on 2025-02-04, a placeholder ask before the pair traded. ETH has the same fault up to 2025-03-27. SOL, HYPE and ZEC had no hedged day beyond 2 %.

### Cluster 44: floor carry from first real trading (registered before running)

Registered after seeing cluster 37, so it counts as a new trial. Firm-wide trial count 44. Identical rules, except each coin starts on its first day with at least $100k of spot volume. No other change, whatever this shows.

### Cluster 44 result: passes every gate except the trade count, and the Sharpe overstates it

Sharpe 7.50, CAGR 4.6 %, vol 0.6 %, max drawdown 0.3 %, double-cost Sharpe 6.00, 57 position changes against the 100 required. Trailing 12 months +3.05 %. Funding while in the position: BTC 8.8 %, ETH 8.8 %, SOL 7.7 %, HYPE 19.3 %, ZEC 10.2 %/yr of notional. Basis about 0 to -0.5 %/yr.

The Sharpe is high because almost nothing moves, not because the return is large. Bridge failure and auto-deleveraging are not in this sample and could lose far more than the sample shows. HYPE is the exception on bridge risk, as its spot is native. So it is a yield on idle USDC with a hidden tail, not a Sharpe-7 strategy.

## 5. Forward scoring (registered before the first forward day)

`apex/fund/hl_shadow.py`, from 2026-11-05, no capital, no orders.

- `floor_carry`: cluster 44's rules. CANDIDATE after 12 weeks with a positive net return and no book day worse than -1 %. FAILED if any book day is worse than -1 %, or net return is not positive at 12 weeks.
- `binance_carry`: live Binance funding is unreachable from this connection, so the signal is rebuilt from Binance's published premium files, one day late. The same bar as the macro shadow: 52+ weeks, t >= 2, mean above zero.

CANDIDATE changes nothing by itself. The owner decides, and the real risks need checking first: margin top-ups on the short, bridge exposure per coin, and exact spot fees at the size traded.

### Cluster 45: how much is lost in the live version of `binance_carry`? (registered before running)

Over cluster 43's dates, compare the signal from Binance's actual funding file with the live version: rebuilt from premium files and one day late. Firm-wide trial count 45. The forward test runs either way; this measures how much the live version keeps.

### Clusters 43 and 45 results, and the whole record of `binance_carry`

Untouched months 2026-04-04 to 2026-09-30, before funding: Sharpe 1.95, t 1.37, double cost 1.55, so it continues as a lead under cluster 43's rule. The registered assumption that funding adds about 1.2 %/yr was wrong: on the holdout funding made up nearly all the profit (price +0.1 %, funding +2.7 %, costs -0.6 % a year before vol targeting).

With real funding (all held coin-days covered): actual signal Sharpe 2.62, CAGR 30.5 %, max DD 4.1 %, t 1.84. Live form, rebuilt and one day late: Sharpe 2.16, CAGR 26.3 %, max DD 6.5 %, t 1.52. Rebuilt rankings match actual at a median of 0.906.

Whole record 2024-01 to 2026-09, no new choices: Sharpe 1.34, CAGR 14.1 %, max DD 15.6 %, bootstrap 95 % DD 19.0 %, PF 1.21, PSR 0.99, t 2.23, 6,002 trades. **DSR 0.59 against the 0.90 required: fails.** By year 1.68, 0.48, 1.99. One day late 1.62, double cost 1.03, triple cost 0.71. Random signals: mean -0.55, best of 30 0.85. 58 % of months positive. Correlation to BTC -0.12.

It is the strongest book APEX has that can run on Hyperliquid, and it stays unfunded until forward results earn it.

### Cluster 40 result: top five fails, and the measurement is weak

Top five by prior return over volatility: Sharpe -0.55, CAGR -68.8 %, DD 98.4 %. All eligible vaults: -0.30, CAGR -57.3 %. Beat all vaults in 21 % of months. 1,241 of 3,212 histories have a single point at -90 % or worse, and points are 13 days apart, so deposits and withdrawals are reaching the index. Eligible vaults per month: median 13.5, minimum 1. The conclusion that selection adds nothing is safe. The size of the loss is not. Choosing vaults this way is dropped.

HLP is not a free lead despite Sharpe 1.84 and CAGR 35.5 % as printed. By year 72 %, 24 %, 8 %. Trailing 12 months +7.3 %, trailing 6 months +1.0 %, and the three latest quarters -0.4 %, +0.8 %, +0.1 %. Its capital fell from $604M at peak to $151M. The record is mostly an earlier, more profitable venue, and a depositor today gets recent returns plus the tail from a bad liquidation. Not funded.

## 6. Second search (registered 2026-11-04, before running any of it)

Firm-wide trial count goes to 48. All three use the same development and locked holdout dates as cluster 38: development to 2025-06-30, holdout 2025-07-01 to 2026-04-03, opened once, only for what passes development at Sharpe > 0.75 net with positive one-day-late and double-cost Sharpe. Passing still means forward scoring, not capital.

### Cluster 46: the funding gap between venues, hedged

Earlier tests used the gap as a directional signal. This collects it with price hedged: short the perp on the venue paying more, long it on the venue paying less.

- Binance stands in for OKX, because OKX is blocked on this connection and is the owner's second venue. **A pass says the idea is worth testing with OKX data, and says nothing about OKX itself.** Binance is not an execution venue here.
- Gap: 3-day mean of Hyperliquid funding minus Binance funding, annualised. Known at the close.
- Eligible: cluster 38's universe, with a price on both venues, and a trailing 30-day median absolute log price gap under 2 %. That rejects two different tokens with one ticker.
- Enter at an absolute gap of at least 30 %/yr. Leave under 10 %/yr, on a sign flip, or on losing eligibility. At most 10 pairs, largest gaps first.
- Each pair is 10 % of capital in notional per side, unlevered by volatility and not vol targeted, so the book reports its real return on capital at 2x margin per venue. Idle capital earns nothing.
- Cost: both legs on entry and on exit. Hyperliquid 4.5 bp taker, the other venue 5 bp, plus 2 or 6 bp slippage per leg.
- Daily return per pair: position times (Hyperliquid funding minus Binance funding, plus Binance return minus Hyperliquid return), so any drift in the price gap counts.
- Before results are read, compare the bulk funding file with the hourly API record where they overlap. If they disagree, the gap may not exist and the run is void.

### Cluster 47: forced flows

Through cluster 38's balanced book at 10 % vol, with random-signal control.

- `liq_reversal`, daily: minus the sign of the day's return, times notional liquidated over 30-day mean volume. Expects forced selling to reverse. A coin with no liquidation record that day has a zero signal.
- `oi_growth_fade`, Monday: minus the 7-day growth in open interest. Expects crowded new positions to lose.

### Cluster 48: new listing decay

`young_short`, Monday, same book: long the oldest third by days since first volume here, short the youngest third. Ties broken by 30-day volume, so column order cannot decide them. Expects heavily marketed new coins to decay, with funding paid included.

The wallet test (cluster 39) runs as registered when its download finishes.

### Clusters 46 to 48 results: nothing survives the holdout

The bulk funding file matches the hourly API record exactly over the overlap (78 coins, 10 days), so cluster 46's precondition holds, on a short overlap.

| Signal | Development Sharpe | One day late | Double cost | Holdout Sharpe | Verdict |
|---|---|---|---|---|---|
| `venue_gap` | 4.69 | 3.95 | 0.32 | -1.69 (late -3.44, double cost -7.77) | fails |
| `young_short` | 1.90 | 1.77 | 1.84 | -0.69 (late -0.83, double cost -0.75) | fails |
| `oi_growth_fade` | 0.45 | 0.14 | -0.01 | not opened | fails development |
| `liq_reversal` | -3.34 | -4.03 | -6.33 | not opened | fails development |

`venue_gap` by development year: 2023 18.32 (+7.7 %), 2024 6.89 (+12.1 %), first half of 2025 -2.09 (-2.6 %). So the gap was large and has been closing. On the holdout it earned 6.0 %/yr of funding and 1.7 %/yr of price gap, on a mean of 3.5 open pairs, against 9.6 %/yr of cost. The gap still exists, and taker costs take more than all of it.

### Cluster 49: carry rotation across every hedgeable pair (registered 2026-11-04, before downloading the data)

Floor carry holds five fixed coins. Any coin with both a spot market and a perp on Hyperliquid can do the same trade on one venue, and alts may pay more.

- Pairs: BTC, ETH, SOL, HYPE, ZEC, PUMP, PURR, ENA, MON, XPL, FARTCOIN, PENGU, SEI, XMR, each using its most traded spot token today. That list is who is listed today, so it has survivor bias. A pair enters only after 30 days of spot history.
- Eligible daily: trailing 30-day spot volume of at least $200k a day, computed from spot candles, known at the close.
- `carry_rotation`: up to 5 pairs with the highest trailing 7-day funding. Enter at 15 %/yr or more, leave under 5 %/yr or on losing eligibility. 20 % of the book each, 1.5x capital per notional as in cluster 37, idle capital earns nothing.
- `hype_carry`: HYPE alone, cluster 44's entry and exit rules. No bridge risk, the only pair that has none.
- Cost per side: perp 4.5 bp plus 2 bp slippage (6 bp outside the 10 largest), spot 7 bp plus 2 bp slippage (10 bp outside BTC, ETH, SOL, HYPE, ZEC). Both legs in and out.
- Whole record from each pair's first eligible day, as history is too short to split. Firm-wide trial count goes to 49. Reported against cluster 44's five fixed coins over the same dates, plus trailing 12 months, one-day-late, and double cost.
- Passing means forward scoring only. A Sharpe here mostly reflects low measured volatility, so the deciding numbers are return on capital, the worst day, and the trailing 12 months.

### Cluster 49 first result, and a fault in its assumptions

`carry_rotation` 2024-12 to 2026-11: Sharpe 5.28, CAGR 9.2 %, max DD 0.5 %, worst day -0.29 %, DSR 1.00, 68 trades against 100 required, so it fails the trade count. One day late 8.8 %. Trailing 12 months +7.93 %, 6 months +4.55 %. Beats the five fixed coins by 4.44 %/yr (t 3.76). All 23 months positive. `hype_carry`: CAGR 12.9 %, then 15.7 % in 2025, +4.8 % in 2026 so far, trailing 12 months +6.05 %.

Attack on it, nothing fed back into the rules. PURR is 40.5 % of funding. Without PURR 6.03 %. Native tokens alone, PURR and HYPE, 5.40 %, trailing 12 months 2.97 %. So most of the excess rests on bridged tokens. Cost times 5 still gives 4.45 %.

**The fault:** the test charges nothing for margin. At 1.5x capital the short sits at 2x, so a rise of about 45 % loses its margin, and spot on this venue does not back the perp without portfolio margin, whose rules are unconfirmed. PURR rose 113 % in one day (2024-12-12) while held, and FARTCOIN, PUMP, PENGU, ZEC and HYPE each rose over 200 % within 30 days.

**Margin model, added before seeing its effect.** The monitor runs at least hourly. Each held pair tracks a reference price from entry.

- Each 25 % move from the reference, either way, resizes both legs back to the book's weight: a quarter of the notional at the full two-leg cost, and the reference moves by that step.
- A day whose high is 45 % or more above the reference counts as a liquidation: 5 % of the pair's notional lost, plus re-entry of both legs, and the reference resets to the close.
- Assumed numbers, not measured ones. Reported with the model at the registered 5 % and at 15 %. Forward scoring charges 5 %.

**Tail not in any backtest:** a Unit bridge failure would leave a bridged spot token near zero while its short gains only on the way down. With five bridged pairs open that is up to 67 % of capital. No record of 23 good months can price that, and the worst measured day says nothing about it.

### Forward scoring for `carry_rotation` (registered before its first forward day)

In `apex/fund/hl_shadow.py` from 2026-11-05, no capital, margin model included. CANDIDATE after 12 weeks with annualised net return of at least 4 %, a cash-like hurdle, and no book day worse than -1 %. FAILED if any book day is worse than -1 %, or the 12-week hurdle is missed. It also needs 32 more position changes to reach the 100-trade gate. CANDIDATE changes nothing by itself.

### Cluster 49 with the margin model: `carry_rotation` fails

Liquidation loss 5 % (registered): Sharpe 0.91, CAGR 2.4 %, DD 3.1 %, worst day -0.97 %, trailing 12 months +4.77 %, PSR 0.88, DSR 0.34. Loss 15 %: Sharpe -1.36, CAGR -7.9 %, DD 17.3 %, worst day -2.30 %. 218 resizes, 15 liquidations: PURR 13, PUMP 1, FARTCOIN 1. The first run's 9.2 % was mostly the absence of this charge, and the answer hangs on an assumed number that hourly data before April 2026 cannot measure. The forward entry above is withdrawn as written and replaced by cluster 50.

### Cluster 50: carry rotation that refuses violent coins (registered 2026-11-04, before running)

Same rules as cluster 49 plus one: a pair is eligible only if its largest one-day rise (high over the prior close) in the trailing 90 days is under 20 %, known at the close, and it has 90 days of history. A 45 % day is then far outside what the coin has recently done, though nothing prevents it.

Also apply the margin model to `floor_carry` and `hype_carry`, which have not been charged for it. Firm-wide trial count goes to 50. These dates have been seen, so **this cannot pass as a backtest result. Only the forward run can confirm it.** Forward rule as registered for cluster 49, charged at 5 %, replacing `carry_rotation`.

### Cluster 50 result, and the carry books with margin charged

| Book | Margin model | CAGR | Max DD | Worst day | Trailing 12 months | Liquidations | Trades |
|---|---|---|---|---|---|---|---|
| `carry_rotation` | none | 9.2 % | 0.5 % | -0.29 % | +7.93 % | none charged | 68 |
| `carry_rotation` | 5 %, registered | 2.4 % | 3.1 % | -0.97 % | +4.77 % | 15 | 68 |
| `carry_rotation` | 15 %, registered | -7.9 % | 17.3 % | -2.30 % | +0.60 % | 15 | 68 |
| `rotation_calm` | 5 % or 15 % | 3.0 % | 0.3 % | -0.24 % | +3.27 % | 0 | 28 |
| `floor_carry` | 5 % | 3.6 % | 0.9 % | -0.72 % | +1.39 % | 2 | 57 |
| `floor_carry` | 15 % | 2.1 % | 3.4 % | -2.05 % | -1.31 % | 2 | 57 |
| `hype_carry` | 5 % or 15 % | 12.3 % | 0.6 % | -0.41 % | +5.61 % | 0 | 7 |

A fault in the registered model, found after seeing its result: a coin at +24 % from its reference needs only another +17 % to count as liquidated, though an hourly monitor would have resized at +25 %. Measured from the prior close instead, `carry_rotation` has 6 liquidations and makes 5.7 % at 5 %, 1.3 % at 15 %. This change favours the book and came after the result, so it is reported and the registered verdict stands. It does show the answer depends on a number nobody has measured.

Against 4 % cash, the only book clearly ahead over the last year is `hype_carry`, and most of its record is 2025 (+15.0 %, then +4.4 % in 2026 so far). It is one token and has 7 trades. All of these fail the 100-trade gate. Nothing here is alpha, and none of it earns capital.

Forward scoring now charges all three carry books for margin at 5 %. `floor_carry` keeps its registered verdict. `hype_carry` and `rotation_calm` must also reach 4 % annualised. `carry_rotation` is not scored.

### Cluster 39 result: wallet skill does not earn a forward test

2026-04-15 to 2026-11-04, 373 eligible wallets of 2,000 fetched, no holdout possible.

| Book | Sharpe | CAGR | One day late | t |
|---|---|---|---|---|
| `follow_smart` | 2.22 | 23.0 % | 2.19 | 1.64 |
| `follow_control` | 0.79 | 8.1 % | 1.20 | 0.58 |
| `fade_dumb` | -2.01 | -17.6 % | -0.22 | -1.48 |

The bar was Sharpe above 1, t of at least 2, a positive one-day-late result, and a beat over control. It misses t, and the beat over control is +12.7 %/yr at t 0.83, which is noise. **Fails.**

Fading the worst wallets lost money, so their positions were right too, as were the random group's. That points at the shared positioning of large wallets over these seven months, not at skill, and seven months cannot separate it from one market regime. Persistence is real but small: rank correlation 0.140 (p = 0.007). Between 67 % and 81 % of wallets in every skill group made money after t0, which suggests the listing favours survivors despite its near-zero wallets.

**One later look, fixed now:** on or after 2027-05-01, delete `data/hl/wallet_fills/` and rerun this test on the same wallets, chosen by the same pre-t0 score, scoring only dates after 2026-11-04. That costs nothing until then and needs no new code beyond the date filter. Firm-wide trial count stays 50, and it counts as a new cluster then.

## 7. Where the search stands (2026-11-04)

50 trial clusters, 14 of them Hyperliquid searches. **No book passes every gate.** What is left to learn comes from forward dates, as every untouched period has been used. Adding more backtests now raises the bar for everything and produces more lucky results, so the search pauses until forward data exists, or until a source of new data appears. The ideas not run, and why:

- `venue_gap` with maker orders on untouched dates. It needs OKX data, and OKX is blocked here. Binance can only stand in for it.
- Premium reversion by the hour. Hourly data starts in April 2026, and 13 bp round trip is high for it.

## 8. New strategies at the owner's request (registered 2026-11-05, before running)

The owner asked for new strategies rather than a pause. Firm-wide trial count goes to 53. Gates unchanged.

### Cluster 51: `hl_core`, the two best books together

Half of capital in `binance_carry` at 10 % vol, half in `hype_carry` with the margin model at 5 %, rebalanced daily, 2024-12-05 to 2026-09-30, the dates both cover. Fixed split, not fitted. These dates have been seen, so this tests whether combining helps, and only a forward run can confirm it.

### Cluster 52: `hype_flow`, the fee buyback

Most of the venue's fees buy HYPE, so heavy trading should mean more buying.

- Venue volume: all perps' daily candle volume in USD. Signal on when its 7-day mean exceeds its 30-day mean at the close.
- Book when on: long HYPE, short BTC, equal risk by 30-day volatility, 10 % vol, flat otherwise. Funding and 6.5 bp per side charged.
- Development to 2025-06-30. **Holdout 2025-07-01 to the latest close, opened once**, only with development Sharpe above 0.75 and positive one-day-late and double-cost Sharpe.
- Control: the same pair held every day. HYPE was picked knowing it survived and rose, so `hype_flow` must beat the control on the holdout to count.

### Cluster 53: `weekly_reversal`

Through cluster 38's balanced book and dates, Mondays: long the worst 7-day returns, short the best, among the 50 largest. Random-signal control printed. Same development bar and locked holdout as cluster 38.

### Clusters 51 to 53 results

**`hl_core` passes every gate as registered, the first Hyperliquid book to do so:** 2024-12-12 to 2026-09-30, Sharpe 2.37, CAGR 12.9 %, vol 5.2 %, max DD 5.4 %, bootstrap 95 % DD 8.1 %, PF 1.40, PSR 1.00, DSR 0.94, 6,009 trades, t 3.19, trailing 12 months +15.53 %, 73 % of months positive. The two sleeves correlate at 0.011, and correlation to BTC is -0.28.

Attack, nothing fed back into the rules:

| Change | Sharpe | CAGR | DSR | All gates |
|---|---|---|---|---|
| Binance sleeve one day late | 2.73 | 15.1 % | 0.98 | yes |
| Late and double cost | 2.40 | 13.2 % | 0.94 | yes |
| Double cost | 2.05 | 11.1 % | 0.86 | no |
| Triple cost | 1.73 | 9.2 % | 0.75 | no |
| HYPE funding cut 25 % | 2.09 | 11.2 % | 0.87 | no |
| HYPE funding cut 50 % | 1.51 | 8.4 % | 0.64 | no |
| HYPE funding cut 75 % | 1.45 | 7.6 % | 0.61 | no |
| From 2025-04-01 only | 1.33 | 7.2 % | 0.54 | no |
| From 2026-01-01 only | 2.45 | 13.9 % | 0.85 | no |

Every variant makes money. The pass itself is narrow: DSR 0.94 falls to 0.80 if the spread of trial Sharpes is twice what is assumed, and to 0.91 at 100 trials. Quarters: +2.9 %, +9.0 %, -2.7 %, -1.4 %, +4.9 %, +1.9 %, +3.8 %, +4.1 %. Worst day -1.19 %. Gross on the Binance sleeve is 0.69x median and 1.19x at most, so margin is not a constraint at 3x.

Limits. Both sleeves were chosen after seeing results, on dates already seen, and the record is under two years. HYPE is one token. Its short has had no liquidation under the margin model, which uses assumed numbers. The trial count handles selection only in part, so **this is the strongest book APEX has, and it is not yet a live result.**

`hype_flow`: development 1.21, holdout 1.78, double cost 1.68, one day late 1.98. It beat the control by 1.0 %/yr at t 0.14, so **it fails**: the signal adds nothing. The control, long HYPE and short BTC every day, made 20.8 % a year on the holdout, but it was chosen knowing HYPE rose, so it is a one-token bet and not a result.

`weekly_reversal`: development -0.95, one day late -0.51, double cost -1.30. Fails, holdout not opened.

### Forward rules for `hl_core` (registered before its first scored day)

Half capital in each sleeve as registered, from 2026-11-05, no capital and no orders, using the live one-day-late Binance sleeve. The Binance sleeve is scaled to 10 % vol by trailing volatility once it has 30 live days, and before that by the median scale of its record.

- CANDIDATE after 12 weeks: annualised net return of at least 4 %, max drawdown under 10 %, and no day worse than -3 %.
- FAILED on a day worse than -3 %, on drawdown of 10 % or more, or on missing the return at 12 weeks.
- CANDIDATE lets the owner decide on a small live start. Real fills must then be compared with the costs assumed here, starting with the spot side.

### Correction to the leverage table given to the owner on 2026-11-05

That table scaled the whole of `hl_core`. The HYPE sleeve holds spot, which cannot be levered here without portfolio margin, whose rules are unconfirmed. So 5x, 10x and above were not available as shown. Only the Binance sleeve can be levered, and cluster 54 tests that.

### Cluster 54: `core_turbo` (registered 2026-11-05, before running)

Half capital in `hype_carry` at its existing size. Half in `binance_carry` at a higher volatility target, reduced as the whole book falls: the sleeve's scale is multiplied by max(0, 1 - drawdown / 25 %), using the book's drawdown from peak through the prior day. Two levels fixed now: 20 % and 30 % sleeve volatility. Firm-wide trial count goes to 54. Costs scale with size. Same dates as cluster 51, already seen, so only a forward run can confirm it.

Reported: the gates, the sleeve's gross on its own capital (it must stay below 5x, the alt perp limit assumed here), and one-year block-bootstrap paths as recorded and at half the Sharpe. Passing does not raise the risk the forward run takes: `hl_core` stays at 1x unless the owner decides otherwise after its verdict.

### Cluster 54 result: more return, and it fails DSR above the base level

| Sleeve vol | Sharpe | CAGR | Max DD | Worst day | DSR | Trailing 12 months | One day late | Double cost, DSR | All gates |
|---|---|---|---|---|---|---|---|---|---|
| 20 % | 1.95 | 18.8 % | 10.1 % | -2.28 % | 0.83 | +24.68 % | Sharpe 2.30, DSR 0.92 | 0.72 | no |
| 30 % | 1.83 | 24.2 % | 14.1 % | -3.29 % | 0.78 | +32.17 % | Sharpe 2.14, DSR 0.88 | 0.65 | no |

Sleeve gross scales from `hl_core`'s record: about 1.4x median and 2.4x at most at 20 %, 2.1x and 3.6x at 30 %, under the 5x limit. One-year bootstrap, median year: +17 % and +21 % as recorded, +6 % and +7 % at half the Sharpe, where the worst 5 % of years are -9 % and -13 %. No path lost 25 % in any of these, because the throttle stops the sleeve, though it cannot stop a gap inside one day and the paths resample only what has happened.

The same throttle on the base 10 % sleeve gave Sharpe 2.46, CAGR 12.7 %, DD 4.8 %, DSR 0.95. That level was reported rather than registered as a rule, so `hl_core` is unchanged.

Scored forward as `core_turbo_20` and `core_turbo_30`, paper only. CANDIDATE after 12 weeks with 4 % or more annualised and drawdown under 25 %. Neither is what the owner should trade until `hl_core`'s verdict is in.

### The provider audit

`apex/provider_audit.py` reads a trade history and reports what a return figure hides. Run on 117 Hyperliquid wallets with 20+ closed cycles, over the same seven months as their returns, so this describes them and predicts nothing:

| Flag | Wallets | Median return after t0, flagged vs other | Lost over 25 %, flagged vs other |
|---|---|---|---|
| Averages down | 50 % | 31.4 % vs 39.6 % | 17 % vs 19 % |
| Grid | 40 % | 30.6 % vs 39.9 % | 15 % vs 20 % |
| Hidden tail | 11 %, 13 wallets | 5.5 % vs 39.6 % | 23 % vs 17 % |
| Martingale | none | not measurable | not measurable |

The first version called averaging down and grids DANGEROUS, 59 % of all wallets. They did not lose more often here, so they now read as a prompt to check the sizing, and DANGEROUS is kept for martingale sizing and hidden tails. This is a seven-month sample with survivors in it, and martingale detection has only been run on synthetic data.

IC Social's leaderboard could not be reached: it sits inside the app, IC's own pages returned an expired certificate, and Pelican's public page was empty. Nothing here says anything yet about the accounts the owner has seen.

## 9. Building toward the fullest system (registered 2026-11-05, before running)

### Cluster 55: `hl_prime`, three unrelated return sources

A third each of capital in `hype_carry` (margin model at 5 %), `binance_carry` at 10 % vol, and the macro perp book (cluster 33's fixed rules, as saved in `reports/fund/perp_book_returns.parquet`) scaled from 6 % to 10 % vol. Rebalanced daily, 2024-12-12 to 2026-09-30. Firm-wide trial count goes to 55.

The macro book uses ETF prices standing in for perps before they listed, and failed alone at Sharpe 0.62. Costs are cluster 33's. Reported with correlations, each sleeve's result on these dates, and the macro sleeve's own Sharpe here, so a lucky recent stretch cannot pass unseen. These dates are seen, so only a forward run can confirm it. It replaces `hl_core` only if it passes every gate and its DSR beats `hl_core`'s 0.94; otherwise it is paper only.

### The market recorder, and what it must answer

`apex/hl_recorder.py` records what cannot be downloaded later: every trade with both wallets, best bid and offer, order book depth, funding, premium and open interest. Nothing is decided from it until there is enough of it. The first question has a fixed comparison: **do the slippage figures every test here assumes, 2 bp for large coins and 6 bp for small ones, match the real book?** Half the spread plus walking the book, per side, at $1k, $10k and $100k, per coin. If reality is worse, the results above are overstated and that gets written here.

### Cluster 55 result: `hl_prime` fails, `hl_core` stays

2024-12-12 to 2026-09-30: Sharpe 1.70, CAGR 9.1 %, max DD 3.6 %, DSR 0.73, trailing 12 months +9.86 %. `hl_core` on the same dates: Sharpe 2.37, CAGR 12.9 %, max DD 5.4 %, DSR 0.94. The macro sleeve is unrelated (correlation -0.10 to the Binance sleeve, 0.02 to HYPE) but returned only 1.2 % a year at 10 % vol here, Sharpe 0.16. It reduces drawdown and costs more return than that is worth. Fails the DSR gate and the replacement rule. Macro keeps its own forward run, which will show if a longer record changes this.

### The recorder's first answer: assumed slippage looks conservative at small size

15 minutes on 2026-11-05 around 02:45 UTC, 45 coins, 84 depth snapshots each, no reconnects. Slippage per side on `hl_core`'s own positions, weighted by position, against about 3.5 bp assumed on the same weights:

| Account | Median | 95th percentile | Weight beyond recorded depth or too thin |
|---|---|---|---|
| $10,000 | 0.76 bp | 1.71 bp | 0 % |
| $100,000 | 1.16 bp | 2.38 bp | 21 % of snapshots |
| $1,000,000 | 2.38 bp | 3.75 bp | 60 % of snapshots, so this understates it |
| $10,000,000 | 3.77 bp | 5.10 bp | 82 % of weight, so not a usable figure |

This is one quiet quarter hour with resting depth only, and a rebalance lands whenever it lands. Snapshots too thin to fill were left out rather than priced, so anything with a high too-thin share is understated: the first version kept 10 levels and now keeps all 20. It is not grounds to lower the costs in any test. The HYPE spot leg was not recorded, and spot is the most expensive side. Maker fills are not measured yet.

The tape holds both wallets on every trade. In this sample the top 10 of 2,230 wallets were 40 % of two-sided volume and the top 100 were 77 %.

### Faults found reviewing the order runner before any testnet run

- Spot order ids were readable text. Hyperliquid requires 0x and 32 hex characters, so testnet would have rejected every spot order. Fixed.
- The runner acted about once a day, while the margin model assumes an hourly watch, and the 10 % and -3 % limits were read only when it traded. It now looks every hour: a limit breach flattens within the hour, and a 25 % HYPE move resizes both legs at once.
- Nothing noticed a broken hedge. Each cycle now records the unhedged share of equity and writes down anything of 1 % or more. A spot wallet short of USDC buys what it can and says so. Moving USDC between wallets stays manual until a real testnet run confirms how it behaves.

### Maker orders: the test and the bar (registered 2026-11-05, before any result)

`apex/hl_maker.py`, on the recorded tape. Every 5 minutes per coin, both sides, a decision is simulated. Each path is costed against the mid at the decision, so a fill that came just before the price ran away is charged for it.

- Taker: 4.5 bp plus half the spread.
- Maker: rest at the touch at 1.5 bp. Filled only if the price trades through, or if opposite-side volume at the price exceeds the whole queue shown at the decision, which assumes last in line. Otherwise cross at the horizon as a taker, at the prices then.
- Horizons 1, 5 and 15 minutes.

Bar to use it: at least 30 days of tape, and at least 1 bp saved per side at one horizon on both the median coin and `hl_core`'s position weights. Until then all tests keep taker costs. Execution changes nothing about signals, so this adds no trial.

### Cluster 56: wallet flow (registered 2026-11-05, before any of its data has been read)

Firm-wide trial count becomes 56 when this runs, not before.

- Aggressor from each trade's side. Each wallet's skill: mean 1-hour markout, in bp of the mid, of its aggressive fills over the trailing 14 days, needing at least 50 of them. Informed wallets: the top 50 at each hour. Forming the list uses no fill less than 1 hour old.
- Signal per coin per hour: their net aggressive USD over the last hour, over the coin's trailing 7-day mean hourly volume.
- Book: balanced top and bottom third across the recorded coins, flat under 15 with a signal, hourly, 10 % vol, taker costs from the tape's real spreads, funding charged.
- Controls: 50 wallets at random from those with 50+ fills, and the signal one hour late.
- When: at 90 days of tape or more. The last 30 days are locked until development passes at Sharpe above 1 net, with positive one-hour-late Sharpe, and a beat over the random wallets at t of 2 or more. At least three months of unseen tape then has to confirm it before any capital is discussed.

## 10. Stronger strategies and a multi-strategy book (registered 2026-11-06, before running)

The owner wants more return, by compounding, from several strategies rather than one. `hl_prime` showed that adding an unrelated sleeve with no return only dilutes, so a sleeve must earn its place first. Firm-wide trial count goes to 57 when these run: cluster 56 stays reserved and uncounted until its data exists. Gates unchanged. Code: `apex/hl_multi.py`.

### Cluster 57: three cross-sectional effects not tested before in APEX

Every Binance USDT perp ever listed, delisted coins included (`data/universe`), from 2022. Universe on each date: the 50 largest by trailing 30-day median quote volume, with at least 60 days of history. Mondays, long the top third and short the bottom third with equal counts, inverse-volatility, book at 10 % vol. Costs are `apex/broad.py`'s: 5 bp taker plus 2, 5 or 10 bp slippage by volume rank. Funding as paid. A position is taken at the close of the signal day and a delisted coin closes at its last close.

| Signal | Long the coins with | Why it might pay |
|---|---|---|
| `low_vol` | The lowest 30-day daily volatility | Traders who want leverage or a big win overpay for volatile coins |
| `lottery` | The smallest best single day in 30 days | Demand for lottery-like coins, documented in equities and crypto |
| `resid_mom` | The highest 28-day return, skipping the last day, after removing BTC at a 90-day beta | Coin-specific momentum, without the market move that made plain `xs_mom` fragile |

Development 2022-03-01 to 2024-12-31. **Locked holdout 2025-01-01 to 2026-09-30**, opened once, only for a signal that passes development at Sharpe above 0.75 net, with positive Sharpe when a day late and at double cost, and with the random-signal control's mean at or below zero. It survives the holdout at Sharpe above 0.5 net, with both stresses positive. No parameter changes after a result.

### Cluster 58: `hl_multi`

Half of capital stays in `hype_carry`, which holds spot and cannot be levered. The other half is an active book: causal inverse-volatility weights (90 days) over `binance_carry`, the survivorship-free `ts_trend` from `apex/broad.py`, and every cluster 57 signal that survives its holdout. `ts_trend` and `binance_carry` are in whatever cluster 57 shows, so this rule cannot be fitted to its result.

The active book runs at 10 %, 20 % and 30 % volatility. At 20 % and 30 % its scale is multiplied by max(0, 1 - drawdown / 25 %) using the whole book's drawdown from peak through the prior day, as in cluster 54. Dates 2024-12-12 to 2026-09-30 against `hl_core` on the same dates and the same trial count, and the active book alone from 2022-03-01 for its longer record. The dates are seen, except for any surviving cluster 57 signal's holdout, so only a forward run can confirm it.

It replaces `hl_core` as the lead forward book only if it passes every gate and its DSR beats `hl_core`'s at 57 trials. Otherwise any level with positive net return is scored forward on paper beside it. Nothing here adds capital.

### Cluster 57 result: two pass development and both fail their holdout

858 perps, 2022-01-01 to 2026-09-30. Random-signal control on development: mean -0.69, sd 0.49, best 0.39.

| Signal | Development Sharpe | Late / double cost | By year | Holdout Sharpe | Late / double cost | By year | Result |
|---|---|---|---|---|---|---|---|
| `low_vol` | 0.88 | 0.66 / 0.79 | 2022 -0.29, 2023 0.38, 2024 2.25 | 0.28 | 0.14 / 0.20 | 2025 1.17, 2026 -0.79 | Fails holdout |
| `lottery` | 0.77 | 0.41 / 0.64 | 2022 -0.61, 2023 0.85, 2024 1.75 | 0.20 | 0.07 / 0.10 | 2025 0.91, 2026 -0.65 | Fails holdout |
| `resid_mom` | 0.30 | 0.33 / 0.08 | 2022 0.23, 2023 0.42, 2024 0.23 | Locked | | | Fails development |

Neither enters `hl_multi`. The control's mean of -0.69 is the book's cost and funding drag on a random signal, so these Sharpes are measured net of a real handicap. It is reported rather than used to excuse the result. Both holdouts were opened once and are spent.

### Cluster 58 result: `hl_multi` passes at 10 % and does not replace `hl_core`

As registered: half in `hype_carry`, half in `binance_carry` and `ts_trend`. 2024-12-12 to 2026-09-30, at 57 trials. Correlations: `binance_carry` to `ts_trend` 0.26, each to `hype_carry` 0.01. Own Sharpes: 1.24, 0.37, 7.55.

| Book | Sharpe | CAGR | Vol | Max DD | MC95 DD | PF | DSR | Trailing 12 months | Worst day | All gates |
|---|---|---|---|---|---|---|---|---|---|---|
| `hl_core` | 2.37 | 12.9 % | 5.2 % | 5.4 % | 8.1 % | 1.40 | 0.93 | | | yes |
| `hl_multi` 10 % | 2.25 | 12.3 % | 5.2 % | 4.0 % | 6.8 % | 1.39 | 0.92 | +15.51 % | -0.96 % | yes |
| `hl_multi` 20 % | 1.77 | 17.4 % | 9.3 % | 8.6 % | 13.2 % | 1.30 | 0.76 | +25.10 % | -1.96 % | no, DSR |
| `hl_multi` 30 % | 1.57 | 21.8 % | 13.1 % | 12.5 % | 18.9 % | 1.27 | 0.66 | +33.02 % | -2.96 % | no, DSR |
| Active half alone, from 2022-03 | 1.00 | 10.9 % | 11.0 % | 14.5 % | 23.0 % | 1.17 | 0.29 | | | no, DSR |

The 10 % level passes every gate, but 0.92 does not beat 0.93, so under the registered rule `hl_core` stays the lead book. The trade count given to the gates leaves out `ts_trend`'s trades. That understates it, and the gate is met regardless.

**Half of `hl_multi`'s summed return is the HYPE sleeve, which is one token.** It made +13.26 % in its first 6 months and +5.37 % in the last 12. With the HYPE sleeve's return halved the 10 % level is Sharpe 1.70, CAGR 9.0 %, DD 5.4 %. With it at zero, Sharpe 1.13, CAGR 5.9 %, DD 6.7 %. The active half's record is the longer test, at Sharpe 1.00 by 2022 0.10, 2023 0.79, 2024 1.56, 2025 0.84, 2026 1.69, and it does not pass DSR by itself. Diversification here lowers drawdown and the reliance on one token. It has not raised the return on risk.

### Forward rules for `hl_multi` (registered 2026-11-06, before its first scored day)

Scored from 2026-11-07, a day no result has been seen for. No capital and no orders. The same rules, with what live data allows: `binance_carry` as `hl_core` scores it, and `ts_trend` on Hyperliquid's own prices, volumes and funding, as Binance's daily files are not current. The research record used Binance's survivorship-free set, so this is a difference to watch. Until 30 live days exist, the trend sleeve starts at its record's median vol scale of 0.962 and the active book at 1.139.

- `multi_10`: `hl_core`'s bar. CANDIDATE after 12 weeks with at least 4 % annualised, drawdown under 10 % and no day worse than -3 %. FAILED otherwise.
- `multi_20`, `multi_30`: `core_turbo`'s bar. CANDIDATE after 12 weeks with at least 4 % annualised and drawdown under 25 %.

### Cluster 59: `majors_trend`, long or flat (registered 2026-11-06, before running)

Carry books earn from a crowded side, and `ts_trend` pays to be short a market that drifts up. This sleeve holds the other return source: long the largest coins while they rise, and in cash while they do not. Firm-wide trial count goes to 59 with cluster 60.

Every Binance perp including delisted ones. On each day, the 5 largest by trailing 30-day median quote volume with at least 60 days of history. A coin is held if the mean of its volatility-normalised 20, 60 and 120-day returns is above zero, the same signal as `ts_trend`. Each held coin's weight is 20 % annual volatility over its own 30-day volatility, divided by 5, so the sleeve is at most about 18 % vol when all five are held, and flat when none are. Total weight is capped at 1x of capital, so no leverage. Rebalanced daily, taken at the close of the signal day. Costs and funding as cluster 57. There is no vol targeting: re-levering after a flat spell would defeat the point.

Control: the same five coins at the same sizes, always held. The signal has to add something over owning them.

Development 2022-03-01 to 2024-12-31, with the holdout 2025-01-01 to 2026-09-30 opened once if development gives Sharpe above 0.75 net, positive Sharpe a day late and at double cost, and a Sharpe above the control's. It survives at Sharpe above 0.5, with both stresses positive. These dates have been seen for `ts_trend`, whose signal this shares, so the holdout is less clean than cluster 57's. The sign rule and sizes are new and fixed here.

### Cluster 60: `hl_multi` with `majors_trend`

Runs only if cluster 59 survives. Half of capital in `hype_carry`. In the active half, a third of capital in `majors_trend` at its own sizes, and two thirds in cluster 58's inverse-volatility book of `binance_carry` and `ts_trend`, because inverse-volatility weights would pile into a sleeve that has just been flat. The active half runs at 10 %, 20 % and 30 %, as in cluster 58. Replaces `hl_core` as lead only if it passes every gate and its DSR beats `hl_core`'s at 59 trials. Otherwise it is scored forward on paper, and the 20 % and 30 % levels only if positive.

### Cluster 59 result: `majors_trend` fails development, so cluster 60 does not run

Development: Sharpe 0.65, CAGR 7.4 %, vol 12.2 %, DD 14.4 %, one day late 0.34, double cost 0.59, by year 2022 -1.27, 2023 1.14, 2024 1.00, worst day -3.78 %. The control, always holding the same coins: Sharpe 0.66, CAGR 10.7 %, DD 23.4 %, 2022 -1.55, 2023 1.54, 2024 1.54. It misses the 0.75 bar and does not beat holding, so the signal lowers risk and return about equally, with no gain on risk. The holdout stays locked. Cluster 60 was conditional and does not run, so the firm-wide trial count is 58, not the 59 written above.

### Cluster 61: `hype_carry` financed under portfolio margin (registered 2026-11-06, before running)

Every test so far holds 1.5 of capital per unit of hedged HYPE, as a standalone short needs its own margin. Hyperliquid's own documentation now describes portfolio margin: "Spot and perp pnl offset each other, protecting against liquidation on the perp position", HYPE counts as collateral at 65 % loan to value, and borrowing is priced at `0.05 + 4.75 * max(0, utilization - 0.8)`. Read from the public API on 2026-11-06: USDC borrow 5.0 %, supply 3.28 %, utilization 73 %, HYPE funding at its 10.95 % floor.

**This is the same edge at a lower capital charge. It is not a new signal.** Firm-wide trial count goes to 59. Same entry and exit rule, costs and dates as `hl_core`, 2024-12-12 to 2026-09-30. `apex/hl_pm.py`.

- Units of hedged HYPE per unit of capital, `L`: 1.0, needing no borrowing, then 1.5 and 2.0, borrowing `L - 1` at 5 % a year while in the trade. Out of the trade, capital earns zero, as in every other test.
- The 25 % resize rule stays and is charged on the larger size, though portfolio margin may not need it: the documentation's example must reduce by a +100 % move on BTC, at a lower LTV than HYPE. A liquidation is charged at 5 % if a day's high passes the level from the published formula, `(1 - b) / 0.26625` over the last reference, where `b = (L - 1) / L`: +276 % at `L` 1, +150 % at 1.5, +88 % at 2. That reading of the formula is mine and is unconfirmed, as the page does not define how unrealized perp profit enters the balance.
- Stress, reported for each: borrow at 10 %, and funding cut by half.
- The book: half `binance_carry` at 10 % vol and half this sleeve, as `hl_core`. `hl_multi` at 10 % with `L` 1 is reported beside it.

Only `L` 1 can replace `hl_core`, as it borrows nothing, and only if it passes every gate with a DSR above `hl_core`'s at 59 trials. `L` 1.5 and 2 are paper only if positive under both stresses. None of this can be real before portfolio margin is seen working on an actual account: it needs over $10k of account value, the two documentation pages disagree on the upper limit ($5M and $25M), and they warn that it falls back to ordinary margin when caps are hit and that "users should not expect a deterministic liquidation sequence". Portfolio margin has run for a few months, while the record assumes it for two years. HYPE supplied as collateral earns nothing today (0 % supply rate) and would forgo staking at about 2.37 % if it cannot be both.

### Cluster 61 result: `pm_core` at `L` 1 passes and becomes the lead forward book, with limits the numbers do not show

The old capital charge through the new code matches the record to 8.67e-19 a day, so the arithmetic is the record's. 2024-12-12 to 2026-09-30, at 59 trials. 43 resizes, no liquidations at any level.

| Book | Sharpe | CAGR | Vol | Max DD | DSR | Trailing 12 months | Borrow 10 %: Sharpe, CAGR | Funding halved: Sharpe, CAGR | All gates |
|---|---|---|---|---|---|---|---|---|---|
| `hl_core` | 2.37 | 12.9 % | 5.2 % | 5.4 % | 0.93 | | | | yes |
| `pm_core` `L` 1 | 2.90 | 16.3 % | 5.2 % | 4.5 % | 0.99 | +17.05 % | 2.90, 16.3 % | 2.02, 10.9 % | yes |
| `pm_core` `L` 1.5 | 3.41 | 20.1 % | 5.4 % | 3.4 % | 1.00 | +17.97 % | 3.19, 18.6 % | 2.13, 11.8 % | yes |
| `pm_core` `L` 2 | 3.85 | 24.0 % | 5.6 % | 3.0 % | 1.00 | +18.89 % | 3.42, 21.0 % | 2.22, 12.7 % | yes |
| `hl_multi` 10 %, `L` 1 | 2.77 | 15.7 % | 5.3 % | 3.2 % | 0.98 | | | | yes |

Under the registered rule `L` 1 replaces `hl_core` as the lead forward book. `L` 1.5 and 2 stay positive under both stresses, so they are scored on paper.

**These Sharpes should not be believed at face value, and the DSR does not correct for this.** The gain is financing rather than skill, and a sleeve with Sharpe near 7 on one token mostly says daily data cannot see its risk:

- Every dollar is on one venue, and half or more of it is that venue's own token. A hack, a bad-debt event or a halt could stop the short's profit being collected just as the spot falls. The record contains no such event, and hedged returns are blind to it. This is the main risk and it grows with `L`.
- Trailing 12 months is +17 % to +19 % across the three levels, while the headline runs from 16 % to 24 %. Much of the higher figures comes from funding before 2025-11. Borrowing adds about 1.8 % a year recently for a much tighter liquidation level.
- Portfolio margin has existed for months, and this assumes it for 22 months. Liquidation order is stated to be non-deterministic and the formula's treatment of perp profit is our reading. A testnet run is what can check this.
- Capacity falls: the HYPE legs grow from a third of capital to a half at `L` 1 and to one times capital at `L` 2, and HYPE is what limits size. Scaling the earlier measurement, the roughly $250k ceiling becomes about $165k at `L` 1 and $83k at `L` 2 for a one-sweep build.

`hl_core` keeps its forward record and its verdict date, and the paper runner keeps running it, as its orders are what the code can really send today. Nothing here moves capital.

### Forward rules for `pm_core` (registered 2026-11-06, before its first scored day)

Scored from 2026-11-07, no capital and no orders, as `pm_core_10`, `pm_core_15` and `pm_core_20` for `L` 1, 1.5 and 2, on `hl_core`'s bar, with interest at the USDC borrow rate read from the public API at each scoring run. Before any of it can be real, portfolio margin has to be seen working on a testnet account, including a move large enough to test the offset. It also needs an account above $10k and a decision by the owner on how much to hold on one venue.

### Capacity: first measurement, 2026-11-06

`python -m apex.hl_capacity`, on about one day of tape, with `hl_core`'s targets as of 2026-11-05. Measurement only: no rule changed and no trial was added. Slippage per side, weighted by position, for building every position in one sweep, against the backtest's assumption on the same weights. Taker fees are on top in both columns.

| Equity | Cost bp | 95th pct bp | Assumed bp | Share measurable | Blocked by |
|---|---|---|---|---|---|
| $10k | 0.65 | 2.40 | 3.03 | 99 % | only APT, not yet on tape |
| $100k | 1.47 | 3.66 | 3.03 | 99 % | only APT |
| $250k | 2.18 | 4.53 | 3.03 | 99 % | only APT |
| $500k | 3.13 | 6.16 | 3.53 | 67 % | APT. HYPE perp too thin for the recorded 20 levels |
| $1m | 4.26 | 7.68 | 4.87 | 36 % | HYPE perp and spot too thin. MET, W over 1 % of daily volume |

Read: the ceiling is the HYPE hedge rather than the sleeve, and it sits between $250k and $500k for a one-sweep build. The report still prints "not established" until APT has tape. This is one day, resting depth only, and the worst case for a build. Splitting orders over time could lift it, which needs refill rates the tape can measure later. It says nothing about what size does to funding, and a carry book's return comes from funding. It is not grounds to lower the costs in any test.

Can splitting orders lift the ceiling? `python -m apex.hl_refill`, same tape. An event is 10 seconds of one-sided flow of at least half that side's usual depth within 10 bp, compared with quiet intervals. Lags count from the end of the interval. The tape samples depth every 10 seconds, so 10 s is the fastest this can see.

| Market | Events | Usual depth | Median burst | Depth vs quiet at 10 s / 60 s / 300 s | Price move held, bp at 10 s / 60 s / 300 s |
|---|---|---|---|---|---|
| HYPE perp | 379 | $121k | $110k | 101 % / 94 % / 95 % | 2.9 / 2.6 / 2.7 |
| HYPE spot | 87 | $155k | $144k | 103 % / 97 % / 103 % | 4.6 / 3.4 / 8.4 |

Read: depth comes back within about 10 seconds, but the price does not, so splitting removes the limit on what can be filled and not the cost of moving the market. A burst the size of the $500k book's hedge moves HYPE by about 3 to 5 bp and it stays. The hedge's two legs each pay that. On this evidence, the ceiling above $250k is set by cost rather than by depth, and no higher figure is claimed. This is other traders' flow on one day, and flow that follows news moves prices further than the same size alone, so it may overstate the effect. Our own orders would be the real test, and the testnet's book is too different to give it.

Recorder faults found on the way: it chose its coins once at startup, so a coin entering the book had no tape (APT). It now looks hourly and adds coins to the live connection, checked on the real feed. It logged nothing under pythonw, so a restart on 2026-11-05 at 14:18 UTC has no known cause. It lost under 20 seconds of tape, and `logs/hl_recorder.log` now records the reason for any death it survives long enough to write down.

### Tape checks, 2026-11-05

- A trade's side is the aggressor: buys printed above the mid 91.5 % of the time, sells 8.1 %. The maker test's queue logic holds.
- 3.7 % of recorded trades were replays sent on each connection. They are now dropped when the tape is read. Replays had flattered the first maker figures: on `hl_core`'s weights at 5 minutes, +0.73 bp became -0.77 bp.
- HYPE spot slippage per side, on 73 snapshots: 0.06 bp at $1k, 0.27 bp at $10k, 2.47 bp at $100k (too thin to fill in 16 % of snapshots), against 2 bp assumed. Nothing can be concluded from this much tape.
- Maker result so far, on 0.08 days: saved on `hl_core`'s weights +0.47 bp, -0.77 bp and -1.13 bp at 1, 5 and 15 minutes. On HYPE spot at 5 minutes it lost 1.15 bp, and -10.52 bp at 15 minutes, with a large error. Noise for now: the bar needs 30 days.

### Faults found by failure-testing the order runner, 2026-11-05

No change to any strategy rule or trial count. Each fault was put back on its own afterwards, and a test caught it.

| Fault | Effect | Now |
|---|---|---|
| The hedge reference reset even when a resize was refused or failed | After a 25 % HYPE rise on stale targets the short stayed oversized until another 25 % move, near the 45 % liquidation level the margin model assumes | Reference moves only after a resize that happened. A failed one fires again next hour |
| Stale targets blocked the hedge cut | As above | On a rise, the hedge is cut and the sleeve left alone. Status `resized` |
| Failed orders counted as a day's trade | A rejected short stayed unhedged for 20 hours | Retried next hour until the hedge is within 1 % |
| A held cycle restarted the 20-hour clock | Fresh targets an hour later waited a day | The clock counts from the last cycle that did its job |
| One reading could trip a limit that stays tripped | A bad price could flatten the book until cleared by hand | Re-read after 20 seconds before a new trip. If no second price comes, the first stands |
| Journal written only at the end | A crash after orders went out left no record | Written whatever happens. Status `error`, retried next hour |
| Nothing noticed if the hourly limit check stopped | Up to 30 hours unwatched with positions open | Status view reports it after 3 hours |
| The limit check ran after scoring and, on the PC, after the older fund cycle | About 15 minutes late once a day. A failed fund cycle skipped it, and a hung score would stop it for good | A limit pass runs first in both ticks. On the server, a score over 45 minutes is killed |
| A limit pass could use up the day's trade | A move in the same hour as fresh targets would delay those targets 20 hours | The limit pass leaves the schedule's clock alone and uses its own order ids |
| Targets written in place | A crash mid-write left a damaged file | Written whole or not at all |
| A missing or damaged targets file stopped a flatten | A tripped limit could not get out | A tripped limit flattens without targets. Anything else holds and reports `no_targets` |
| A fault on the paper run skipped the testnet run | One venue's fault stopped the other's limits | Each runs on its own |

Not covered: while the venue's API is down the limits cannot act, and the hourly task runs only while the owner is logged on. Both matter before real money.

## 11. Builder-deployed markets (registered 2026-11-06, before any return, funding rate or spread history was read)

The owner rejects 15 to 20 % a year and wants the leading edge. Another crypto price signal would most likely fail its holdout as the last ones did. Hyperliquid's builder dexes are a new data source with different costs and a different mechanism, and nothing here has been tested on them. Only market names, volume, depth now, fee settings and history start dates were read before these rules were fixed. The download began before this was committed, and none of it has been read. Firm-wide trial count goes to 63. Cluster 56 and 60 stay uncounted. Code: `apex/hl_xyz.py`.

What was found, 2026-11-06:

- `xyz` lists 120 live markets with about $9.6B a day, `io` 14 with about $153M, `para` 33 with about $9M. All are perps on stocks, indices and commodities. The oldest history starts 2025-10-13, and most start in 2026. **Correction, 2026-11-06: this first said 23 delisted `xyz` markets were kept in the data. They are not. See "Survivorship" below.**
- Fees ([trade.xyz](https://docs.trade.xyz/perp-mechanics/fees)): growth mode taker 0.9 bp and maker 0.3 bp at the base tier, standard taker 9 bp and maker 3 bp. 132 of 143 `xyz` markets show growth mode. This is the deployer's choice with a 30-day cooldown, so it can end. The crypto books pay 4.5 bp.
- Spreads now are 0.1 to 4.4 bp on the top 30, with $3k to $3M within 5 bp a side. These are one Friday snapshot.
- Pricing ([oracle](https://docs.trade.xyz/perp-mechanics/oracle-price), [specifications](https://docs.trade.xyz/llms-full.txt)): when the underlying is shut, the oracle follows this venue's own book, and when external prices return it snaps to them on the next tick. US stocks are external from Sunday 8:05 PM ET to Friday 8:00 PM ET. Commodities from Sunday 6 PM to Friday 5 PM ET. Weekend mark bounds are 2 % on SP500, 3.5 % on XYZ100, 4 to 5 % on metals and oil, and mostly 5 to 10 % on single stocks.
- Funding ([funding](https://docs.trade.xyz/perp-mechanics/funding)) has a multiplier of 0.5 on most markets, is hourly, and is capped at 4 % an hour.

This changes one earlier call. Section 1 dropped weekend gaps on judgement: the study cited did not test drift or reversal. A reversal has a mechanism now, a thin book that sets its own oracle until the outside price returns, so it gets tested.

Common rules:

- Costs per side: the market's fee as above, plus slippage of 1 bp for the top ten by trailing 30-day median volume, 3 bp to thirtieth, 8 bp for the rest. Today's growth status applies to all dates, because its history per market is not public. That flatters early dates, so a run with every market at the 9 bp standard rate is always printed. It is not a gate, and any book that depends on growth mode will say so in its result.
- Development through 2026-06-30. Locked holdout 2026-07-01 to 2026-11-06, opened once per book, only after passing development: Sharpe above 0.75 net, late version positive, double cost positive, and the stated control. It survives at Sharpe above 0.5 with both stresses positive. Gates are as ever. Passing means forward paper, not capital.
- **These samples are short and one bull market long. No result here can stand as a long record, and only a forward run can confirm one.**

### Cluster 62: `weekend_fade`

On `xyz` markets with a trailing median of at least $1M a day, known at Friday's close. 4-hour bars. The weekend's move is the log change from Saturday 00:00 UTC to Sunday 20:00 UTC. If it is 1 % or more either way, go against it at Sunday 20:00 and close at Monday 04:00 UTC. Every market's external price returns inside that window. One times capital per weekend, split by inverse 30-day volatility. The Sunday side pays twice the slippage because it crosses a weekend book. Funding is charged. The late version reads the move from a bar earlier and enters at the same time. Control: random direction on the same markets, 30 runs, mean at or below zero.

### Cluster 63: `overnight`

Long `xyz:XYZ100` and `xyz:SP500` equally from 20:00 UTC to 12:00 UTC the next day, Monday night through Thursday night, with no weekends. This tests whether the overnight premium in US equities reaches these perps at 0.9 bp. Trades each way, so only these fees could make it possible. The late version enters at 00:00 UTC. The control is the two markets simply held with funding paid and no cost: development needs a higher Sharpe than that, because this history is a bull market. The hours left out are printed.

### Cluster 64: `xyz_carry`

Each Monday's close, among the 40 most traded `xyz` markets with at least $1M a day: long the lowest trailing 7-day funding, short the highest, a third each side, at inverse 30-day volatility, at least 15 names or flat, 10 % volatility target. The late version is a day late. Control: random signal through the same book, 30 runs, mean at or below zero.

### Cluster 65: `dex_gap`

One underlying on two dexes, compared across all three. Short the side paying more trailing 7-day funding and long the other. Enter at a gap of 15 %/yr or more, leave under 5 %/yr or when the sign flips. Up to 5 pairs at a fifth of capital each, 1.5 of capital per hedged unit, idle capital earns nothing. Each side needs $100k a day trailing, and a 30-day median price gap under 1 %, or they are not the same thing. Slippage per side 3 bp on `xyz`, 8 bp elsewhere. A leg moving 45 % against its last reset is charged 5 % of the pair's capital. The history is too short to split, so this one is judged on the whole record against the gates, a day late and at double cost, and only a forward run can confirm it.

### Clusters 62 to 65 results: `weekend_fade` passes, three fail

Run after re-reading recent bars so that none still forming counted. 168 markets, 2025-10-13 to 2026-11-05, at 63 trials. Shown at one times capital per trade, except `xyz_carry` at 10 % volatility.

| Book | Period | Sharpe | Return | Max DD | Late | Double cost | Standard fee | Control | Verdict |
|---|---|---|---|---|---|---|---|---|---|
| `weekend_fade` | Development, 25 weekends | 1.93 | +11.24 % | 4.1 % | 0.25 | 1.35 | 1.34 | random mean -1.25, best 1.59 | passes |
| `weekend_fade` | **Holdout, 18 weekends, opened once** | **3.69** | **+17.35 %** | 1.7 % | 3.61 | 3.08 | 3.20 | | **survives, all gates** |
| `overnight` | Development | -0.55 | -4.14 % | 8.3 % | -1.30 | -1.51 | -3.88 | simply held 0.99, hours left out -0.14 | fails, locked |
| `xyz_carry` | Development | -3.06 | -15.80 % | 16.9 % | -3.21 | -3.25 | -3.35 | random mean -0.63, best 2.49 | fails, locked |
| `dex_gap` | Whole record, 2026-09-03 on, 36 trades | -0.05 | | 1.0 % | -0.79 | -0.70 | -0.87 | | fails |

The trade count the report prints for the holdout, 1380, covers the whole record. The holdout itself has 399 legs, which is still above the gate. The 60 % a year it annualises to from 18 weeks means nothing and should not be quoted.

**Attempts to break `weekend_fade`, on seen dates. None changes a rule.** Scripts: `scripts/attack_weekend_fade.py` and `scripts/attack_weekend_fade2.py`, run with the repo on `PYTHONPATH`.

| Check | Development | Holdout | All 43 |
|---|---|---|---|
| Mean net a weekend, t | +0.437 %, 1.50 | +0.905 %, 2.39 | +0.633 %, 2.73 |
| Same 8 hours always long, all eligible | -0.097 % | -0.120 % | -0.107 %, correlation with the book -0.05 |
| Enter on the first trade after the signal, no funding | +0.325 %, 1.11 | +0.904 %, 2.35 | +0.567 %, 2.41 |
| Signal a bar old | +0.048 %, 0.14 | +0.917 %, 2.31 | +0.403 %, 1.55 |
| Saturday 20:00 to Sunday 16:00, no reopen near | +0.969 %, 2.80 | -0.044 %, -0.19 | +0.545 %, 2.33 |

What this supports:

- It is not bull market drift: holding long over those hours lost a little. Most profit is from fading weekend rises, +22.05 % from shorts and +5.16 % from longs.
- It is not a stray last trade. Entering after the signal keeps the holdout whole.
- Timing fits the mechanism: of gross +0.79 % a weekend, +0.41 % comes Sunday 20:00 to Monday 00:00 and +0.37 % Monday 00:00 to 04:00, as external prices return. On the holdout, the same trade away from a reopen earns nothing.
- It is broad on the holdout: 76 % of 66 markets gained and the top five made 35 %. Costs would have to be about five times the assumed to erase it.

What still counts against it:

- **The evidence is thin.** t of 2.73 on 43 weekends, one of 63 trials, is about what the best of that many could reach by luck. The holdout alone, t 2.39, is the cleaner test, and it is 18 weekends in a single stretch. The DSR of 0.99 should not be taken at face value.
- The first half is weak by itself: development t is 1.50, the stale signal there is 0.14, three weekends made most of its gain, and the same trade away from a reopen earned more than the registered one. So the mechanism is not clean in those months.
- Without its best 3 weekends the whole record falls from +30.54 % to +14.86 %.
- The cost is assumed, not measured, and weekend books are the worst case.
- **Capacity is small.** Against the volume in each entry bar over the holdout: at $10k legs take a median 0.13 %, at $100k 1.29 % with 16 % of legs above a tenth of the bar, and about 9 % when weighted by book share. At $1M about half the legs exceed a tenth. Treat the limit as tens of thousands of dollars until the tape says otherwise.
- The venue can change the terms. Bounds, fees and the oracle's design are the deployer's, and many others can find this.

The exit at Monday 12:00 looked better on these dates, t 3.35 over the whole record. It stays at 04:00, as moving it now would be fitting. It may be tested as its own trial on forward data.

The verdict is unchanged: `weekend_fade` earns the forward run it would have had anyway, with the verdict at 26 weeks. No capital. `overnight`, `xyz_carry` and `dex_gap` keep their paper records under the rule below and start with their failures beside them.

### Cluster 66: `xyz_crowd` (registered 2026-11-06, before running, after seeing cluster 64)

`xyz_carry` lost at Sharpe -3.06 on development, so the opposite side is the obvious follow-up: long the highest 7-day funding and short the lowest, otherwise the same book, costs and dates. A random control there had a best of 2.49, so a large number here can be chance. Firm-wide trial count goes to 64. The idea comes from having seen development, which therefore proves nothing. Only the holdout judges, and it is unread for this signal. It opens once if the bar passes, and it survives at Sharpe above 0.5 with both stresses positive. It is scored forward either way from 2026-11-07, verdict at 12 weeks.

### Cluster 67: `multi_fade`, the fade beside `pm_core` (registered 2026-11-06, before running)

The owner wants several strategies compounding together. A quarter of capital is set aside as margin for the fade and otherwise idle, and three quarters run `pm_core` at `L` 1. Each weekend's whole fade position is a fixed share of all capital: 25 %, 50 % or 100 %, which is one, two or four times the set-aside. Firm-wide trial count goes to 65. From `weekend_fade`'s first trade to 2026-09-30, the end of `pm_core`'s record, reported with the gates, at double cost, with half the fade's average edge removed and with all of it removed. Every date has been seen, so only a forward run can confirm it. These are scored from 2026-11-07 as `multi_fade_25`, `multi_fade_50` and `multi_fade_100`, verdict at 26 weeks. CANDIDATE needs a net gain, Sharpe above 0.5 and a higher Sharpe than `pm_core_10` alone. FAILED otherwise, or at any time on a 10 % drawdown. `pm_core` stays the lead book until one does that. The fade's real cost must be measured first, and no capital moves on a paper verdict.

### Clusters 66 and 67 results

`xyz_crowd`: development Sharpe 2.68, late 2.82, double cost 2.48, and **holdout -2.65**, late -1.91, double cost -2.85, -9.62 % over 128 days. **Fails.** With `xyz_carry` at -3.06 on the same development months, the sign of this signal swapped between the two periods, so it is noise, and no further variant will be tried. It keeps its paper record under the registered rule.

`multi_fade`, 2025-12-01 to 2026-09-30, at 65 trials. The fade's correlation with `pm_core` on the days it trades is 0.13.

| Book | Sharpe | Annual | Max DD | Worst day | All gates | Half the fade's edge | Double cost | No fade edge |
|---|---|---|---|---|---|---|---|---|
| `pm_core` alone | 2.47 | 13.9 % | 2.6 % | -0.85 % | no, DSR 0.86 on these 10 months | | | |
| `multi_fade_25` | 3.44 | 17.8 % | 2.1 % | -0.95 % | yes | 13.6 % | 15.8 % | 9.6 % |
| `multi_fade_50` | 3.55 | 25.7 % | 2.5 % | -1.61 % | yes | 17.0 % | 21.5 % | 8.8 %, DD 4.9 % |
| `multi_fade_100` | 3.34 | 43.0 % | 4.4 % | -2.94 % | yes | 23.8 % | 33.6 % | 7.2 %, DD 9.2 % |

The dates have all been seen, the fade is one thin 43-weekend result, and its record inherits every limit written above. These are reasons for a paper run and nothing more. If the edge is real, this is how much more it could make. If it is not, the far right column is roughly the outcome, and it is worse than `pm_core` alone. Capacity is set by the fade: at 100 % exposure the tens-of-thousands limit above applies to the whole account, and all of `pm_core`'s limits apply as well.

### Cluster 68: `night_fade` (registered 2026-11-06, before running, after seeing cluster 62)

If `weekend_fade` is real, the same mechanism should appear on weeknights wherever the home exchange shuts and the oracle follows this venue's own book until it reopens. That gives about four times the events and a test that does not lean on weekends. Only the session rules and market names were read to set this, from the [specification index](https://docs.trade.xyz/perpetuals/specifications-and-schedules/specification-index.md), and no return for these hours. Firm-wide trial count goes to 66.

- Markets: single stocks listed on Asian exchanges. Korea `SKHX`, `SMSN`, `HYUNDAI`. Hong Kong `MINIMAX`, `ZHIPU`, `SHEIN`. China `GIGADEV`, `CXMT`, `UNITREE`, `CAMBRICON`. India `RELIANCE`, `JIO`. Japan `KIOXIA`, `SOFTBANK`. Delisted `CATL`, `AMEC`, `INNOLIGHT`, `YMTC` and `IBIDEN` were named too, but have no history at the venue. US-listed versions such as `SKHY`, `TSM` and `BABA` are left out, as they trade on external prices 24/5, and so are the indices, whose closed hours are short or follow futures.
- Reference price at 12:00 UTC, or 16:00 UTC for Japan, whose night session ends at 15:00. Monday to Thursday nights: if the move to 20:00 UTC is 1 % or more, go against it at 20:00 and close at 04:00 UTC. Every reopening falls inside that window: Japan 23:20, Korea 00:01, Hong Kong and China 01:30, India 03:45. Sunday nights belong to `weekend_fade`, so no event is counted twice.
- Size, filters, costs and doubled entry slippage as `weekend_fade`, at one times capital per night. The late version reads the move a bar earlier. Control: random direction, 30 runs, mean at or below zero. Development through 2026-06-30, holdout to 2026-11-06, opened once. The bar is unchanged.
- It is scored forward from 2026-11-07 either way, verdict at 12 weeks. Exchange holidays are not removed, as that history is not on file, so some nights have no reopening. That can only weaken the result.

Passing would strengthen the case for the mechanism, but these markets are few and often related, and they rose together in this period, so a pass is not independent proof.

### Cluster 68 result: `night_fade` fails its holdout, and this counts against `weekend_fade`

At 66 trials, one times capital per night. Development: Sharpe 1.64, +28.86 %, max DD 26.4 %, worst night -13.60 %, 58 nights, late 1.31, double cost 1.15. It passed the bar, though a random control reached 4.44 on those months, so the number never stood out. Holdout, opened once: **Sharpe -0.01, -3.88 % over 74 nights**, max DD 21.8 %, late 3.24, double cost -0.78, standard fee -0.73. **Fails.**

The stale version's 3.24 beside -0.01 for the same nights is not a lead. Two nearly identical rules that far apart say noise, and it will not be tried as a variant.

The test was chosen as a check on the mechanism behind `weekend_fade`, and it did not support it on weeknights in these markets. That lowers the confidence owed to `weekend_fade`, though it does not settle it: this was a small related group with a large idiosyncratic spread and one short period, while weekends have longer closures, thinner books and many more markets. The result stands as written above, with this beside it. `night_fade` keeps its paper record under the registered rule. No further variants of a closed-session fade will be run on these dates, as more of them would only produce a lucky one.

### Cluster 69: `full_stack`, the three best at full size at once (registered 2026-11-06, before running)

The owner wants the books' returns to add, and accepts more exposure to get that. They only add if each holds its full size on the same capital, so this book does that: the HYPE hedge at `L` 1, `binance_carry` at 10 % volatility on the whole of capital, and `weekend_fade` at one times capital. It is twice `pm_core` plus the fade, less 5 % a year on a quarter of capital borrowed against the HYPE to back the fade's margin. The hedge's liquidation level is taken as if at `L` 1.25. There is no throttle, as a throttle would stop them adding. Firm-wide trial count goes to 67.

Reported from `weekend_fade`'s first trade to 2026-09-30, with the gates, against `pm_core` alone, and with the fade at double cost, the fade's edge halved and gone, HYPE funding halved, the carry book's edge gone, and all three halved. Every date has been seen, so only a forward run can confirm it. Scored from 2026-11-07 at a verdict of 26 weeks. CANDIDATE needs a net gain, Sharpe above 0.5 and a higher Sharpe than `pm_core_10` alone. FAILED otherwise, or at any time on a 25 % drawdown, not 10 %, since this book is meant to carry more.

**A paper runner, `apex/live/stack_exec.py`, sends this book's orders to a paper venue from the same hourly tick.** It has no testnet or mainnet path. It uses real prices and charges funding at each market's current rate, unlike `hl_core`'s paper runner, whose results leave funding out and show only that its orders work. Limits: flat at a 25 % drawdown or an 8 % day, until cleared by hand. The fade goes on in the first tick from Sunday 20:00 UTC, is not chased after 22:00, and comes off at the first tick from Monday 04:00. Its fills are at a flat cost, so its record shows that the book can be run, while the scored record is the evidence.

What this cannot show:

- Whether one account can really hold it. By our reading of the docs the HYPE could back the perps, but `xyz` markets margin apart from portfolio margin and need real cash. Whether borrowed USDC can be moved there is unknown. A testnet account has to show this.
- Whether size is available: the fade's limit applies to the whole account, tens of thousands of dollars.
- **What a venue failure costs, which no backtest here contains.** At one times capital in spot HYPE, a 50 % fall in HYPE with the short's gain out of reach is a 50 % loss, and the fade and carry positions would be stuck on the same venue. Stacking does not create this risk, but it stops any of the capital being elsewhere.

### Cluster 69 result: `full_stack` passes every gate on seen dates

2025-12-01 to 2026-09-30, at 67 trials. Hedge liquidation level +200 % by our reading of the formula, with no liquidations. Estimated margin use on live targets 41 % of what the HYPE could back, before any fade, and about 71 % with one, at assumed leverage.

| Case | 10 months | Annual | Sharpe | Max DD | Worst day |
|---|---|---|---|---|---|
| `pm_core` alone | +11.41 % | 13.85 % | 2.47 | 2.55 % | -0.85 % |
| **`full_stack`** | **+52.11 %** | **65.47 %** | **3.46** | **5.98 %** | **-3.42 %** |
| Fade at double cost | +43.75 % | 54.61 % | 3.04 | 6.54 % | -3.50 % |
| Half the fade's edge | +34.95 % | 43.32 % | 2.55 | 8.02 % | -3.74 % |
| No fade edge | +19.68 % | 24.07 % | 1.56 | 10.34 % | -4.06 % |
| HYPE funding halved | +46.45 % | 58.11 % | 3.17 | 6.59 % | -3.43 % |
| Carry book's edge gone | +36.01 % | 44.66 % | 2.56 | 8.52 % | -3.46 % |
| All three edges halved | +22.85 % | 28.03 % | 1.78 | 10.28 % | -3.76 % |

All gates pass: PSR 1.00, DSR 0.98, bootstrap 95 % drawdown 9.3 %, profit factor 1.75. This is not 65 % a year in hand. Ten seen months, one good stretch for all three, and a book chosen after seeing its parts. The stress rows take away edge but contain no venue failure, and the limits written under the registration all apply, above all the question of whether one account can hold it and the size limit of tens of thousands of dollars. Under its rule it is scored from 2026-11-07 and runs on the paper venue. `pm_core` stays the lead until a verdict says otherwise.

The first real test of the paper runner, with live prices, funding rates and targets in a scratch folder, sent 32 orders with none failed, a hedge gap of zero, and the weekend trade on and off at its hours.

### Correction: what `hl_core`'s paper runner measures

`PaperVenue` charges no funding, by design: it exists to exercise orders. So its equity, reported to the owner on 2026-11-06 as +0.50 %, leaves out the funding that is most of a carry book's income, and is not a measure of the book. The scored record, `hl_core_daily.parquet`, is. The new runner has funding.

### Clusters 70 to 73: what was missed (registered 2026-11-06, before running)

The owner asked for what was missed, for more profit. Firm-wide trial count goes to 71. Only names, history dates and volumes were read to set these. All are scored forward from 2026-11-07 whatever they show, with no capital, at 12 weeks, and 26 for `weekend_nh`.

An idea looked at and not tested: leveraged ETFs decay, so short `SOXL` against three times `SMH`. Hedged daily the two match and the decay is gone. Hedged rarely, it is a bet that volatility is mean reverting, with a large loss in a trend. There is no free decay here, and cluster 71 tests the only narrower form that has a reason behind it.

**Cluster 70: `twin_gap`.** One asset listed twice, whose prices must meet: `SKHX` and `SKHY`, `KR200` and `EWY`, `JP225` and `EWJ`, and any market with one name on two dexes. The gap is the log price ratio less its median over the previous 180 bars, needing at least 60. At 1 % or more, short the rich one and long the cheap one, until the gap is under 0.25 %, changes sign, or 30 bars pass. Decided on one bar's close and filled at the next, so a stray print cannot be both signal and fill. Up to 5 at once, a fifth of capital each, 1.5 of capital per hedged unit. Each needs $100k a day. Slippage is rank based and doubled on both sides. Funding is charged. History is too short to split, so it is judged whole against the gates, and needs Sharpe above 0.75, positive with a further bar's delay and at double cost, and above a random-side control's mean. A leg's margin is not modelled: moves are expected small, and a large move would be a loss not shown here.

**Cluster 71: `lever_gap`.** `SOXL` to three times `SMH`, `KORU` to three times `EWY`, `SNXX` to two times `SNDK`. `SOXL` follows a different index from `SMH`, so that pair has a real tracking difference. When the 24-hour log gap between the ETF and its multiple is 1.5 % or more, trade it back for 24 hours, filled a bar later. One times capital across the three, $100k a day each. Whole record, same bar as `twin_gap`.

**Cluster 72: `premium_fade`.** While external prices run the oracle is fair value, and the premium in the funding history says how far this market has left it. Among the 20 most traded `xyz` markets with $1M a day, from Monday 04:00 to Friday 20:00 UTC, go against a premium of 10 bp or more for one 4-hour bar, at inverse 30-day volatility and one times capital. Round trip each bar. Late version a bar later. Random-side control mean at or below zero. Development to 2026-06-30, locked holdout to 2026-11-06, opened once at the usual bar.

**Cluster 73: `weekend_nh`.** `weekend_fade`, skipping weekends where US stocks stay shut on the Monday, as no reopening of theirs falls in the window. This comes from reading `weekend_fade`'s table: the four such weekends, 2026-01-19, 02-16, 05-25 and 09-07, made -0.56 %, nothing, -0.51 % and -0.01 %. It fits the mechanism, and it is four weekends seen first, so its backtest proves nothing. It is scored beside `weekend_fade` to see whether that holds. The holiday list needs extending each year, and `weekend_fade` and `full_stack` stay as registered.

### Clusters 70 to 73 results: all four add nothing

At 71 trials.

| Book | Sharpe | Return | Late | Double cost | Standard fee | Control | Verdict |
|---|---|---|---|---|---|---|---|
| `twin_gap`, 2026-04-19 on, 568 trades | -2.49 | -6.62 % | -3.33 | -5.65 | -4.66 | random side mean -4.90, best -3.73 | fails |
| `lever_gap`, 2026-08-16 on, 258 trades | -3.57 | -2.08 % | -5.70 | -8.56 | -8.99 | random side mean -6.51, best -3.08 | fails |
| `premium_fade`, development | -0.72 | -24.53 % | -0.32 | -2.12 | -4.04 | random mean -1.45, best 1.03 | fails, locked |

`twin_gap` and `lever_gap` beat their random-side controls, whose cost alone is the loss, so some convergence may be real and costs take it. Whether resting orders could keep it is a question for the tape, not for more variants on these dates. They keep their paper records.

`weekend_nh` on seen dates: +31.96 % against `weekend_fade`'s +30.54 %, Sharpe 2.79 against 2.67, as four weekends would suggest. It proves nothing and is scored forward.

### Survivorship: delisted markets are missing from every backtest here

Checked on 2026-11-06. The venue returns no candles and no funding for delisted markets: 23 on `xyz`, 5 on `io`, and 6 of 7 on `para` have no history at all. So 16 % of `xyz`'s listings cannot be seen, and every builder market backtest here sees only survivors. This cannot be repaired. It should matter less for a fade or a hedged book than for one that only buys, and `weekend_fade`'s legs were mostly short, but the size of the bias is unknown, and it is another reason to discount these results. The tape, now holding 80 of these markets, keeps what the venue will not, so forward data will not have this fault for markets on tape.

### Failure cases measured, 2026-11-06, and what they changed

The owner asked what edge cases were not covered. Measured on the record, so that a guard is added only for what can happen:

| Case | What the record shows | What was done |
|---|---|---|
| Funding spike on a weekend leg (venue cap 4 % an hour) | Highest in any market 0.50 % an hour. Of 690 legs, worst 8-hour cost 0.60 %, 99th percentile 0.20 %, and per weekend funding paid the book 0.013 %. Only 3 legs entered above 0.05 %/h against them, and they paid +0.005 % | No entry filter: it would do nothing. An emergency exit at 1 % an hour in the paper runner, which has never fired on this record |
| Market left growth mode | Five live markets are already out: `GOLD`, `MSTR`, `PURRDAT`, `STRC`, `BMNR`. They pay the standard rate in the backtests | A daily watch and alert if any market leaves |
| Position with no price, such as a halt or delisting | No live market had its last bar before 2026-11-01. Delisted ones cannot be checked, as above. 0.46 % of live 4-hour bars had no trades | An alert when a held market has no price |
| One book's fault during scoring | Would have cost every book that day's record | Each book is scored apart, and a failure is reported |
| A US holiday Monday | Four weekends with no US reopening in the window, none positive | `weekend_nh`, scored beside the registered book |

`python -m apex.hl_scoreboard` now shows every forward book in one table, with its backtest and verdict.

### Cluster 74: `stack_guard` (registered 2026-11-06, before running)

Pods are cut as they lose, so a broken strategy cannot take the book down with it. Here `full_stack` is run with `pm_core`'s doubled stream multiplied by max(0, 1 - drawdown / 10 %) and the fade's by max(0, 1 - drawdown / 15 %), each from its own peak through the prior day. A sleeve's paper record carries on while it is cut, so it can return. Firm-wide trial count goes to 72. The limits are set from each sleeve's record: about twice its seen drawdown, 5.1 % and 4.1 %, with room for the fade's thin evidence, so these dates were seen in setting them, and only a forward run can confirm it. Cluster 35's pod rule helped on crypto and hurt on macro, so a better result is not assumed. Over seen dates this may well earn less than `full_stack`. Its purpose is a smaller loss when a sleeve breaks, which this record has barely tested, so it is also run with the fade's edge and the carry book's edge removed. It is scored from 2026-11-07, verdict at 26 weeks, on `full_stack`'s rule.

### Cluster 74 result: `stack_guard` does not earn its place

At 72 trials, the same 10 months as `full_stack`.

| Case | `full_stack` annual, max DD | `stack_guard` annual, max DD |
|---|---|---|
| As tested | 65.47 %, 5.98 % | 56.45 %, 6.38 % |
| No fade edge | 24.07 %, 10.34 % | 17.81 %, 9.37 % |
| Carry book's edge gone | 44.66 %, 8.52 % | 36.26 %, 8.68 % |

It gave up about a seventh of the return, and its drawdown was no smaller as tested and hardly smaller with an edge removed, because these sleeves lose in short sharp stretches that a rule reading the prior day cannot get ahead of. `full_stack` stays unguarded apart from its 25 % stop. `stack_guard` keeps a paper record, since a sleeve breaking slowly has not happened on these dates and that is the case it exists for.

### Forward rules for all four (registered 2026-11-06, before any backtest of them was read)

The owner wants them all running. All four are scored on paper from 2026-11-07 **whatever their backtests show**, with no capital and no orders, because these samples are short and forward days are the only evidence nobody could have fitted. Each scored day stays as scored. Costs and rules are as above, using each market's fee status at the time of scoring.

- `overnight` and `xyz_carry` reach a verdict at 12 weeks. `weekend_fade` and `dex_gap` trade rarely, so theirs comes at 26.
- CANDIDATE at that date needs a net gain and Sharpe above 0.5. `overnight` must also beat `overnight_held`, the same two markets simply held, scored alongside it. FAILED otherwise, or at any time on a 10 % drawdown.
- A book that failed its backtest can still reach CANDIDATE, as forward days are new evidence, and its backtest result stays beside it. CANDIDATE means the paper run earned a closer look. It does not move capital, and a book's real cost must also be measured from the tape first.

### `weekend_fade`'s real cost, measured each weekend

From the first weekend, 2026-11-08, each daily score walks that weekend's positions through the recorded books at Sunday 20:00 and Monday 04:00 UTC, at $10k and $100k, and saves the result in `state/fund/hl_shadow/fade_costs.jsonl`. `python -m apex.hl_status` shows the paper return as assumed and at real slippage, and alerts when the real figure at $10k is above twice the assumption with at least half the book measured. A leg with no tape or too little depth is reported apart, never as cheap. This is measurement and does not change the verdict rule, whose record stays at the assumed cost. A CANDIDATE verdict must still be read beside the real figure, and is worth nothing if the real figure has erased it.

### Taping these markets

The most traded `xyz` markets join the main recorder from 2026-11-06, 80 of them after `weekend_fade`'s legs were seen to reach thin markets, so real costs, including this weekend's reopen, can be set against the assumed slippage (`python -m apex.hl_xyz costs`). This does not change these rules. If the real cost is worse, that goes in the result.

## 12. Quant methods on the long record (registered 2026-11-06, before running)

The owner wants predictive and creative methods tried in earnest. Section 11's markets have about 13 months, and most of them less, which is the reason to stop adding signals there. The crypto perp record is different: 858 perps from 2022-01-01 to 2026-09-30 (`apex/broad.py`), and these three methods have not been run on it. Firm-wide trial count goes to 75. Code: `apex/hl_quant.py`. Only the record's shape was read before these rules were fixed. Costs are `hl_multi`'s: 5 bp taker plus 2, 5 or 10 bp by rank, funding as paid.

Development 2022-03-01 to 2024-12-31 and holdout 2025-01-01 to 2026-09-30, as in cluster 57. That holdout has been opened for other signals, and `binance_carry` and `ts_trend` use signals from those dates, so it is cleaner for a new model than for a variant of an old idea, though not clean. Development bar: Sharpe above 0.75 net, positive late and at double cost, control mean at or below zero. A holdout survives at Sharpe above 0.5 with both stresses positive. Passing earns a forward run, not capital.

### Cluster 75: `xs_ml`, a model of next week's cross section

- Features, 23, each from data through its own day: returns over 1, 3, 7, 14, 28 and 60 days, 30-day volatility, 7-day against 30-day volatility, best and worst day, skew, distance from the 60-day high and low, beta to BTC, residual momentum, funding at 1, 7 and 28 days and its change, volume surge, size, illiquidity, and age. Each is a rank within its day.
- Label: the next 7 days' return, as a rank within its day.
- Model: gradient boosted trees with `max_depth` 3, learning rate 0.05, 200 rounds, at least 200 rows a leaf, L2 of 1. These are fixed here and will not be tuned, because any tuning on these dates would be fitting.
- Training: the 100 most liquid, all history before the first Monday of each month, less an 8-day embargo so that no label reaches into the month. It starts once a year of training exists, so about the first 14 months have no prediction.
- Book: the prediction goes through cluster 57's balanced book, among the 50 most liquid, on Mondays, at 10 % volatility.
- Control: the whole pipeline again with labels shuffled within each day, 5 runs. Reported: weekly rank correlation with its t, and years.

### Cluster 76: `pca_statarb`, residual reversion

After [Avellaneda and Lee](https://doi.org/10.1080/14697680903124632), adapted to these markets. Each day, over the last 60 days among the 50 most liquid with full history: standardise, remove the top 5 principal components, cumulate the residual, and fit a mean-reverting process. Its s-score says how far a market stands from its mean. A market that reverts slower than a 10-day time constant has no score. Short above +1.25 and long below -1.25, out when back inside 0.5 or when the score is lost. Equal risk each side, at inverse 30-day volatility, flat with under 3 on either side, 10 % volatility. It rebalances daily, so cost is the main test, and the result before costs is printed. Late version is a day late. Control: random side at each entry, 30 runs.

### Cluster 77: `regime_mix`, predicting which sleeve

At each month's end: BTC's 30-day return and volatility, mean funding and return spread among the top 50, and each sleeve's last 3 months. A logistic model of whether `binance_carry` will beat `ts_trend` next month, fitted only on finished months, gives the share in carry, starting from 24 months of history. Before that it holds one half, which is the control. With `binance_carry`'s record, this leaves few months, so it is judged whole against the gates and must beat equal shares on the same dates. **The sample is small, and this has low power whichever way it comes out.**

All three are built to be checked: the tests confirm that changing the future cannot change a feature, a score or a prediction, that no fit sees a label reaching past its refit date, that the model finds a planted signal and finds nothing in noise or with shuffled labels.

### Clusters 75 to 77 results

At 75 trials.

| Book | Period | Sharpe | CAGR | Max DD | Late | Double cost | Control | Verdict |
|---|---|---|---|---|---|---|---|---|
| `pca_statarb` | Development | 0.30 | 2.6 % | 13.5 % | -0.10 | -0.60 | random side mean -1.08, best 0.00 | fails, locked. Before costs 1.21 |
| `xs_ml` | Development, from 2023-02-06 | 1.83 | 21.9 % | 8.0 % | 1.67 | 1.62 | shuffled mean -1.18, best 0.01 | passes |
| `xs_ml` | **Holdout, opened once** | **0.28** | 2.5 % | 24.1 % | -0.02 | 0.16 | | **fails.** 2025 1.22, 2026 -0.85 |
| `regime_mix` | Live from 2026-02-28 only | 2.36 | 22.3 % | 3.9 % | | | equal shares 1.81 | beats its control on 7 months, fails the gates. Mean share in carry 0.75, so mostly just more carry. No conclusion |

`pca_statarb` has a return before costs that it loses to 20,939 trades, and a day's delay removes it. That is the shape of a real but short-lived effect, which the tape may one day allow to be tested with resting orders.

### Why `xs_ml`'s accuracy did not pay: the check that followed

`xs_ml`'s weekly rank correlation was +0.13 on development and +0.19 on the holdout, t 7.26, and a figure that strong beside Sharpe 0.28 had to be explained. There is no leak: planted signals are found, noise and shuffled labels give nothing, and future prices cannot change a prediction. Over all 190 weeks:

- It is mostly the low volatility effect that failed in cluster 57, at the same 0.28. Prediction against 30-day volatility has rank correlation -0.71, and volatility alone has a correlation with next week of -0.16.
- Rank correlation flatters it. A volatile coin's typical week is poor, which ranks reward, while its rare large weeks keep its mean up, and a book earns the mean.
- It is a hidden market bet. Its weekly rank correlation has a correlation of -0.54 with that week's market. The spread is +3.34 % a week when the market falls and -1.19 % when it rises.
- The model was never told about funding, and its long side pays 0.53 % a week more than its short side, about 27 % a year.

### Cluster 78: `xs_ml_net`, taught what a book keeps (registered 2026-11-06, before running, after the check above)

The label was the fault: the model was asked for next week's price rank, which is not what a book earns. This one has the same features, model settings and walk-forward, but its label is the return less the funding paid and less the market's move at the coin's known 90-day beta, as a rank within its day. The book is the same thirds at inverse volatility, with its sides sized so that its beta is zero, at 10 % volatility, using betas floored at 0.1 and known the day before. Firm-wide trial count goes to 76. Bar as in section 12. The holdout was opened for `xs_ml`, and what was learned above used it, so it is not clean for this model: passing it earns a forward run and can claim no more. It is reported with its correlation to the market and its prediction's correlation to volatility, to show whether it is a different signal.

### Cluster 78 result: `xs_ml_net` survives its bar, on a holdout that was not clean

At 76 trials, at 10 % volatility.

| Period | Sharpe | CAGR | Max DD | Late | Double cost | Against the market | Other |
|---|---|---|---|---|---|---|---|
| Development, from 2023-02-06 | 2.09 | 24.9 % | 5.7 % | 2.00 | 1.82 | +0.04 | Before costs 2.35. Shuffled labels mean -0.48, best 0.75. 2023 1.89, 2024 2.27 |
| Holdout | **0.64** | 6.6 % | 17.6 % | 0.34 | 0.46 | -0.08 | +11.81 %. 2025 0.71, 2026 0.55. DSR 0.19 |

It clears the bar for a forward run and fails the gates. Taking the funding and the market out of the label did what it should: the market exposure is gone. It is still partly the same effect, as its prediction against volatility remains -0.58. A fall from 2.09 to 0.64 says either that the effect has decayed or that development flattered it, and the choice of label came from reading this holdout, so 0.64 itself is likely flattered.

Against what the book holds, from 2024-12-12: correlation 0.05 with `binance_carry`, 0.01 with the HYPE hedge, -0.06 with the fade on its days. So it is a separate return. Added to `full_stack` over its 10 months:

| Added at | Annual | Sharpe | Max DD |
|---|---|---|---|
| None | 65.5 % | 3.46 | 5.98 % |
| 25 % | 67.0 % | 3.41 | 7.87 % |
| 50 % | 68.5 % | 3.27 | 10.07 % |
| 100 % | 71.0 % | 2.87 | 14.35 % |

So it does not join the stack: the return it adds on these dates costs more in drawdown than it gives. That may change, as it is uncorrelated and these 10 months are short.

### Forward rules for `xs_ml_net` (registered 2026-11-06, before its first scored day)

Scored from 2026-11-07 as `xs_ml_net`, no capital and no orders, on `verdict_turbo`'s rule: FAILED at a 25 % drawdown, or at 12 weeks under 4 % a year. The model is trained once on the whole long record, which ends 2026-09-30, then frozen in `state/fund/hl_shadow/xs_ml_net.joblib`, so nothing after that can reach it. It is applied to this venue's daily data, on which it has never been tested, with two known differences: funding is on file for only the 65 most traded markets, and `age` is capped by the 150 days of history kept. A failure is reported and cannot touch `hl_core`'s record or targets. It may be proposed for the stack only on a forward record that improves it.

## 13. More sleeves for the stack (registered 2026-11-07, before running)

The owner wants more added to `full_stack`. Everything in the stack earns from crowded crypto: funding, and a fade of thin weekend moves. So this round looks first for a return that does not come from there. Firm-wide trial count goes to 82. Code: `apex/hl_more.py`. Positioning ideas that already failed in `apex/positioning.py` are not repeated, and `smart_gap` below is the one new form.

**Long-side bar.** A sleeve that is only long earns the market's drift by chance, so its control cannot be at or below zero. For those three (`tom`, `index_dip`, `capitulation`) the control is the sleeve's own spells on random dates, and development needs Sharpe above 0.75, positive one day late and at double cost, and Sharpe above the control's mean plus two of its standard deviations. The three neutral sleeves use the usual bar, with a control mean at or below zero. Every holdout opens once, for a sleeve that passes development, and survives at Sharpe above 0.5 with both stresses positive. Passing earns a forward paper run, not capital.

### Index sleeves, on 20 years of ETF closes

`SPY` and `QQQ` closes (dividend adjusted), standing in for the `xyz` index perps, half of capital each. Development 2007-01-03 to 2018-12-31, **locked holdout 2019-01-01 to 2026-09-30**. Cost per side 10 bp: the standard taker fee of 9 bp plus 1 bp slippage, not growth mode's 0.9 bp. Funding 10 % a year on notional held, against -0.9 % and +5.5 % measured so far, which also covers the dividends in these closes that a perp does not pay. Idle capital earns nothing. Double cost doubles both. No Sharpe here has been seen on these rules. The rules themselves are public, which is prior knowledge of a kind, and the ETF is a stand-in: the perp's own record is too short to judge.

- **Cluster 79: `tom`.** Long over the last session of each month and the first three of the next, because of month-end pension and payroll flows. Entry at the close before those sessions, exit at the close of the third.
- **Cluster 80: `index_dip`.** Each ETF on its own. Buy the close when RSI(2), Wilder smoothed, is under 10 and the close is over its 200-day average. Sell the close when it is over its 5-day average, or after 10 sessions. An exit and an entry never share a close. The reasoning is paid liquidity: index dips in an uptrend have been reversed by buyers with a mandate.

### Crypto sleeves, on the long record

All 858 Binance perps, delisted coins included, with `apex/hl_multi.py`'s dates, costs and funding: development 2022-03-01 to 2024-12-31, **holdout 2025-01-01 to 2026-09-30**. Those holdout dates have been seen by earlier strategies, not by these rules.

- **Cluster 81: `funding_spike`.** Among the 100 most liquid, excluding BTC. When a day's summed funding is at or above 0.20 %, about 73 % a year, short the coin at that close for three days. At or below -0.20 %, long. Each position has a fixed risk of 0.1 % daily volatility, the book caps at 1 %, and BTC at a 90-day beta (limits 0.1 and 3) hedges the market. No vol targeting, as sparse books get a large scale just before an event. This is the event form of the weekly carry book, so it may prove not to add much beside it. The control takes each day's same counts on random eligible coins.
- **Cluster 82: `capitulation`.** Market: equal weight of the 50 most liquid. When its three-day return falls by 2.5 of its usual three-day moves (60-day daily standard deviation, ended before the fall), long BTC and ETH, half each, 1x capital, for five days, extended by a new trigger. Needs at least 10 events on development; fewer is not evidence and fails.
- **Cluster 83: `alt_weekend`.** The 50 most liquid, at Sunday's close, go long the worst third of Saturday and Sunday's return and short the best third, inverse volatility, at 1 % daily risk, out at Monday's close. The same reason as `weekend_fade` on many more weekends. It is also a test of that mechanism where crypto has no market closing, so a failure here does not count against `weekend_fade`, whose reason is the reopen.
- **Cluster 84: `smart_gap`.** Top traders' position ratio over all accounts' ratio, in logs, last hourly value of each day, lagged an hour. Seven-day mean, z-scored against the coin's trailing 90 days. Through cluster 57's Monday book at 10 % volatility, long where top traders lean longer than the crowd. Only 30 coins have this data and they were chosen later, so this has survivorship the other three do not. The earlier `top_follow` lost at -1.53, on daily rebalancing. A pass must also find a live source before a forward run.

### What follows

A sleeve that survives gets forward rules, registered before its first scored day, and a measurement of what it adds to `full_stack` at full size, also reported with its edge halved. That measurement is a further counted trial.

### Clusters 79 to 84 results: all six fail development, and every holdout stays locked

| Sleeve | Sharpe | Late / double cost | Control mean (best) | Note |
|---|---|---|---|---|
| `tom` | -0.27 | -0.26 / -0.80 | -0.28 (0.26) | The same as random dates, so no edge at this cost |
| `index_dip` | 0.04 | 0.14 / -0.37 | -0.21 (0.22) | 629 trades over 12 years |
| `funding_spike` | 0.41 | 0.63 / 0.08 | -0.53 (0.07) | The closest, and better than chance, but under the bar |
| `capitulation` | -0.07 | 0.10 / -0.10 | 0.17 (1.12) | 60 position changes |
| `alt_weekend` | -0.25 | -1.30 / -1.70 | -2.21 (-1.15) | Better than a random signal, but cost takes it. Not evidence against `weekend_fade`, as registered |
| `smart_gap` | 0.01 | 0.05 / -0.21 | -0.81 (0.79) | |

No rule changes follow these. A failure here is not rescued by a lower cost assumption, as the sign of the result depends on the cost that was fixed in advance.

### Clusters 85 to 88: one book from many weak signals, traded slowly (registered 2026-11-07, before running, after seeing 79 to 84)

Over 80 trials have found about three edges, so another search for one strong signal is unlikely to pay. What has not been tried is what a multi-strategy desk does: pool weak signals into one book, where opposite trades cancel before they cost anything, and trade slowly toward the target. `pca_statarb` made 1.21 before costs and 0.30 after, so cost is what stopped it. Firm-wide trial count goes to 86. Code: `apex/hl_pool.py`. Long record, same dates, costs and bar as cluster 57, with the control's mean at or below zero. Every book is at 10 % vol.

Slow trading, fixed here: each close moves 25 % of the way from the position to the target. A market with no price next day is closed in full. Target: position in proportion to the score at inverse volatility, each side carrying one unit of beta, among the 50 most liquid.

- **Cluster 85: `alpha_pool`.** Mean of seven signals, each ranked across the market each day: `carry`, `low_vol`, `lottery`, `resid_mom`, `reversal` (7 days), `statarb` (cluster 76's score), `ml_net` (cluster 78's walk-forward prediction). All chosen now, equal weight, none removed for having failed alone: a pool's point is that it does not need each member to pass.
- **Cluster 86: `alpha_online`.** The same library. Each month's first day, weight in proportion to exp(trailing 180-day Sharpe of that signal's own slow book, limits -3 and 3), through the day before. Needs 90 days of record.
- **Cluster 87: `statarb_slow`.** Cluster 76's rules as the target, traded slowly. Its holdout has never been opened, so this is the cleanest test in the round. Its control is random sides at entry.
- **Cluster 88: `carry_har`.** A forecast of the next seven days' funding, pooled least squares on the last 1, 7 and 30 days among the 100 most liquid, refitted monthly on finished labels after 365 days. Through cluster 57's Monday book. Must also beat the same book on trailing funding over the same dates, or it adds nothing.

The holdouts of `alpha_pool` and `alpha_online` are not clean: the holdouts of `low_vol`, `lottery` and `ml_net` were opened already, so members were picked knowing them. A pass there earns a forward run, and its Sharpe is not to be taken at face value. Before-cost Sharpe is printed so the gain from slow trading can be seen.

### Clusters 85 to 88 results

| Book | Development Sharpe (before costs) | Late / double | Holdout Sharpe | Late / double | Result |
|---|---|---|---|---|---|
| `alpha_pool` | 0.83 (1.11) | 0.68 / 0.55 | 0.10, total +0.78 % | 0.01 / -0.11 | Fails holdout: 2025 0.94, 2026 -1.15 |
| `alpha_online` | 0.33 (0.60) | 0.13 / 0.06 | locked | | Fails development. Leaning on the recent winner did worse than equal weight |
| `statarb_slow` | 0.75 (1.23) | 0.59 / 0.27 | locked | | Fails at the bar: not above 0.75. Its holdout stays clean and no rule changes |
| `carry_har` | 2.83 (3.09), Monday book on trailing funding 1.85 | 2.52 / 2.57 | 0.77, total +13.90 %, DD 15.0 %, DSR 0.23 | 0.41 / 0.51 | Survives, and its 2.83 is flattered, as below |

Pooling did not do what was hoped: signals that had each faded on the holdout faded together. Slow trading did cut cost, and `statarb_slow` reached the bar from 0.30, which is a real gain and still not a pass.

**How `carry_har`'s 2.83 was checked, on development dates, before its holdout was opened.** No leak: a test changes funding after each of eight dates and the forecast up to that date must not move. Weights are stable across fits, about 0.25 on the last day, 0.16 on the week, 0.17 on the month. The gain over trailing funding is price, 5.2 % against 3.6 % a year in the raw book, not more funding. It decays fast: 1.80 three days late and 0.36 seven days late. Half the coins at random: 1.62, 2.12, 3.45.

**By rebalancing weekday, forecast and trailing:** Monday 2.83 and 1.85, Tuesday 1.69 and 1.48, Wednesday 2.23 and 1.83, Thursday 1.02 and 1.75, Friday 1.95 and 2.22, Saturday 1.66 and 1.81, Sunday 1.58 and 1.25. The means are 1.87 and 1.74. So most of the 2.83 is the luck of one weekday, and the honest gain from forecasting is about 0.13. The same table shows `binance_carry`, which is half of the stack's core, carrying up to a Sharpe of 1 of weekday luck.

## 14. Without one weekday's luck, and across venues (registered 2026-11-07, before running, after seeing clusters 85 to 88)

The owner added Binance on 2026-11-07. Its spot API and data archive answer from this connection and `fapi.binance.com` does not, so nothing needing Binance futures can be traded from here, whatever a test shows. Firm-wide trial count goes to 95. Code: `apex/hl_pool.py` and `apex/hl_cross.py`. Data: `apex/data/cross.py`. Passing earns a forward paper run, not capital.

### Cluster 96: `carry_stagger`, and cluster 97: `har_stagger`

The Monday book's rules, seven times over, each rebalanced on a different weekday with a seventh of the capital. So part of the book trades daily and its total turnover is about unchanged. `carry_stagger` uses 7-day trailing funding, `har_stagger` uses `carry_har`'s forecast. Long record, cluster 57's dates, costs and bar, and development must also beat the Monday book on trailing funding. Both ideas were seen on the weekday table first, and these holdout dates were seen by carry, so a holdout pass here is weak evidence. It decides only whether a forward run starts, beside the Monday book.

### Clusters 89 and 90: `x_carry` and `x_carry_all`, spot on Binance, short on Hyperliquid

Cluster 49's rotation was limited to coins with a Hyperliquid spot market. Holding spot on Binance removes that limit. Every coin on both venues with Binance's USDT spot price within a 3 % median of the perp, as a guard against one ticker for two tokens. Delisted spot pairs are kept. Hyperliquid's bulk files from 2023-06.

- Eligible daily: Binance spot's 30-day median volume at least $5M, Hyperliquid perp's 30-day mean at least $1M. `x_carry` also requires cluster 50's calm rule, largest one-day rise in 90 days under 20 %. `x_carry_all` does not.
- Up to 5 pairs with the highest trailing 7-day funding. Enter at 15 %/yr, leave under 5 %/yr or on losing eligibility. 20 % of the book each at 1.5x capital per notional, idle capital earning nothing.
- Cost per side: Hyperliquid 4.5 bp plus 2 or 6 bp slippage, Binance spot 10 bp plus 2 or 5 bp. Basis drift between the venues is counted. Margin model as in cluster 50, one-day form, 5 % with a 15 % stress.
- Not modelled: time and fees to move margin between venues during a resize, and USDT against USDC.
- Development to 2025-06-30, holdout 2025-07-01 to 2026-09-30, opened once. Development needs above 8 % a year, no day under -1 %, and positive one day late, at double cost and at 15 % liquidation loss. It survives above 6 % a year with all three stresses positive. Carry books have low measured volatility, so return on capital is the test, not Sharpe.

### Cluster 91: `spot_led`

Binance spot's share of a coin's spot and perp volume, seven-day mean less the thirty-day mean before that week. Long a rising share: spot buyers are not on leverage. Through cluster 57's Monday book, dates and bar.

### Clusters 92 and 93: the same market on Binance and `xyz`

Binance lists perps on gold, silver, platinum, oil, gas, copper, indices and stocks that also trade on `xyz`: XAU/GOLD, XAG/SILVER, XPT/PLATINUM, CL/CL, BZ/BRENTOIL, NATGAS, COPPER, SPY/SP500, QQQ/XYZ100, and NVDA, TSLA, MSTR, COIN, AAPL, AMZN, GOOGL, META, MSFT, HOOD, INTC, PLTR, TSM, CRCL. Eligible: trailing 30-day volume at least $5M a day on Binance and $1M on `xyz`. Cost per side of a pair 17 bp, xyz at the standard fee. Development 2026-01-01 to 2026-06-30, holdout 2026-07-01 to 2026-09-30, the usual bar. That is a short record with a three-month holdout. No execution is possible on the Binance leg from this connection.

- **`tradfi_gap`, 4h bars.** The log price gap against its median over the last 14 days. At 0.50 % or more, long the cheap venue and short the rich one, filled at the next bar's close, so a gap lasting one bar is not earned and this is no latency trade. Out at 0.10 % or less, or after 6 bars. 20 % of capital per side per pair, 5 pairs at most. SPY and QQQ follow different index levels, so only the change in their gap matters. Funding on both legs. Control: random side at entry.
- **`tradfi_fund`, daily.** Cluster 46's rule. Gap is the three-day mean of `xyz` funding less Binance funding, annualised. Enter at 30 %/yr, short the side paying more. Leave under 10 %/yr or on a flip. 10 pairs at 10 % of capital per side. Price gap counted. Control: random side at entry.

### Cluster 94: `tvl_gap`

DefiLlama's value locked by token symbol, 28-day log growth less the token's own 28-day price change, a day late. Long the most: more use than the price shows. Monday book among the 150 most liquid, as few of the 50 have a protocol. The symbol map is today's and DefiLlama can restate history, so this has look-back flaws a pass would have to answer.

### Cluster 95: `stable_flow`

Stablecoin supply's 7-day log growth above its 90-day median, a day late: long BTC and ETH, half each, 1x. Otherwise flat. Long-side bar with the sleeve's spells on random dates. Long record's dates.

### Clusters 89 to 97 results

| Sleeve | Development | Late / double | Holdout | Late / double | Result |
|---|---|---|---|---|---|
| `x_carry` | +13.3 % a year, worst day -0.86 %, Sharpe 8.43, 2023-10 to 2025-06 | +13.0 % / +10.4 %, 15 % liquidation +11.5 % | +2.8 %, worst day -0.17 %, DD 0.30 % | +2.7 % / +1.1 %, 15 % liquidation +2.8 % | Fails: under 6 %, and under 4 % cash |
| `x_carry_all` | +17.8 % a year, worst day -0.56 %, Sharpe 11.35 | +17.6 % / +14.7 %, 15 % liquidation +16.9 % | +2.8 %, worst day -0.32 %, DD 0.86 % | +1.7 % / -0.1 %, 15 % liquidation +2.8 % | Fails |
| `spot_led` | Sharpe -0.61 | -0.63 / -0.99 | locked | | Fails, the same as random |
| `tradfi_gap` | Sharpe -0.29, control -4.61 | -0.63 / -3.71 | locked | | Fails. Far better than a random side, so the gap does close, and 34 bp a round takes it |
| `tradfi_fund` | Sharpe -5.03 | -3.51 / -8.08 | locked | | Fails |
| `tvl_gap` | Sharpe -0.59 | -0.39 / -0.84 | locked | | Fails |
| `stable_flow` | Sharpe 1.00, +37.9 % a year, DD 42.7 %, control mean 0.34 sd 0.41 | 0.52 / 0.91 | locked | | Fails: under the control's mean plus two sd, 1.16. Mostly the long market |
| `carry_stagger` | Sharpe 1.05, Monday 1.00 | 0.97 / 0.70 | Sharpe -0.01, total -1.09 % | -0.18 / -0.35 | Fails on Binance's own 50 largest |
| `har_stagger` | Sharpe 2.06, Monday 2.03 | 2.00 / 1.76 | Sharpe 0.03, total -0.33 % | -0.10 / -0.27 | Fails |

The `x_carry` books earned what the funding paid, and it has compressed: 2023 and 2024 were not repeated. Its funding comes from the same crowd as `pm_core`, so this also lowers what to expect from the rest of the core if funding stays low. `tradfi_gap`'s 1.3 % loss against a random side's far larger one is a reason to look again with maker fills on the tape, not a pass.

### Cluster 98: `full_stack_7`, and what the weekday does to the real book (run 2026-11-07, all dates seen)

`carry_stagger`'s -0.01 raised the question of whether `binance_carry`, half of the stack's core, was only a lucky Monday. It is not. It trades this venue's coins, not Binance's 50 largest, and by rebalancing weekday over `full_stack`'s ten months:

| Carry rebalanced | `binance_carry` Sharpe, 2025-01 to 2026-09 | `full_stack` a year | Max DD | Sharpe |
|---|---|---|---|---|
| Monday, as run | 1.15 | 65.5 % | 5.98 % | 3.46 |
| Tuesday | 1.82 | 79.9 % | 5.12 % | 4.12 |
| Wednesday | 1.36 | 59.9 % | 7.56 % | 3.23 |
| Thursday | 1.17 | 59.7 % | 5.68 % | 3.25 |
| Friday | 1.62 | 71.8 % | 4.77 % | 3.73 |
| Saturday | 1.75 | 83.2 % | 5.85 % | 4.21 |
| Sunday | 0.93 | 77.5 % | 4.88 % | 3.99 |
| All seven, a seventh each | 1.57 | **71.0 %** | **4.93 %** | 3.88 |

So 65.5 % was not flattered by its weekday, and the range from weekday alone is 59.7 % to 83.2 %, which is a fair picture of how exact these figures are. All seven is priced here as seven separate books, which leaves out the netting between them.

**Why one signal scores 1.57 here and -0.01 on Binance's 50 largest.** The same construction on the holdout dates, Monday then all seven:

| Universe, prices, funding | Sharpe | Price, a year at 10 % vol |
|---|---|---|
| Binance's 50 largest of every perp, its prices and funding | 0.28, 0.00 | -1.3 %, -5.8 % |
| Binance's 50 largest of coins that are on Hyperliquid at any time, its prices and funding | 2.33, 2.06 | +21.8 %, +18.8 % |
| Hyperliquid's 50 largest at the time, Binance prices and funding | 1.29, 1.63 | +8.0 %, +10.9 % |
| The same, Hyperliquid prices, Binance funding | 1.30, 1.67 | +8.0 %, +11.3 % |
| The same, Binance prices, Hyperliquid funding | 1.24, 1.58 | +8.0 %, +10.9 % |
| The same, Hyperliquid prices and funding | 1.26, 1.61 | +8.0 %, +11.3 % |

Funding is about +8 % to +11 % in every row. The venue of the price or funding hardly matters. What differs is price, by universe. The explanation first written here, that shorting Binance-only coins loses to squeezes, did not hold up: see the correction after clusters 99 to 111. The second row's coin list uses the future and is not tradable. The Hyperliquid rows use each date's own top 50. All 229 plain perps in the venue's volume file have candles, delisted ones included, and no name in the universe lacks a price, so this is not missing delistings. The volume file ends 2026-04-03. That a venue's listing choice carries this much is a dependency worth knowing: if it lists squeeze-prone coins more freely, this edge falls.

Rule that follows: carry shorts stay on this venue's listed coins.

**Forward rules for `full_stack_7` (registered 2026-11-07, before its first scored day).** Scored from its first day beside `full_stack`, on the same 26-week rule and 25 % drawdown limit, with no capital and no orders. `pm_core_7` is `pm_core` at 1 with carry on all seven weekdays, using the Monday book's formula and a median scale for its lower volatility until it has 30 live days. The order runner keeps trading the Monday book. Both are scored so the two can be compared on dates neither has seen. `full_stack_7` does not replace `full_stack` before then, as this comparison was chosen after seeing its result.

## 15. Angles not yet covered (registered 2026-11-07, before running)

The owner asks for more angles. Section 14 showed that carry's edge depends on this venue's coin list, so signals that failed on Binance's list deserve a test on this one, and it suggests the mechanism can be tested directly. Firm-wide trial count goes to 109. Code: `apex/hl_angles.py`. **Every weekly book here is split over all seven weekdays.** Bars are cluster 57's: Sharpe above 0.75, late and double cost positive, control mean at or below zero (a long-side sleeve above the control's mean plus two sd), and a holdout survival at Sharpe above 0.5 with both stresses positive. Passing earns a forward paper run, not capital.

ETF momentum and reversal are not here. `docs/MASTER_PLAN.md` already tested them.

### Clusters 99 to 104: failed signals on this venue's coin list

This venue's own prices and funding, each date's 50 largest by its volume, its taker fee and slippage, 10 % vol. Development 2023-06-13 to 2025-06-30, **holdout 2025-07-01 to 2026-09-30**. `hl_low_vol`, `hl_lottery`, `hl_resid_mom` as in cluster 57, `hl_reversal` on 7 days as in cluster 53, `hl_statarb` as in cluster 76's score, top and bottom third of the score rather than its entry and exit rules. `hl_pool` is the mean rank of those five and Binance-funding carry. These dates were seen by other books, and the choice of list follows section 14, so a pass needs its forward run more than most. The record has about two years of development, and one regime of it.

### Clusters 105 to 107: carry, without the squeezes

- **`carry_beta0`.** `binance_carry`'s signal on this venue's list, sides sized for zero market beta. Must also beat plain seven-weekday carry on the same dates.
- **`carry_calm`.** The same with a filter: a coin is out of the book while its largest one-day close-to-close rise in 90 days is 30 % or more, or with under 30 days of record. Must also beat plain carry on the same dates.
- **`binance_calm`.** The same filter on Binance's own 50 largest, every perp ever listed, seven weekdays, long record's dates. This tests the explanation given in section 14. If squeezes are the reason, this should recover much of what `carry_stagger` lost. Must beat `carry_stagger` on the same dates.

### Cluster 108: `spot_debut`

A perp that has traded for at least a day whose coin gets its first Binance spot market, with $5M or more on its first day. Short the perp at that close for 14 days, fixed risk per position and a BTC hedge, as in `funding_spike`. Coins already on spot when the file starts are not debuts. Long record's dates. Control: the same number of shorts on random eligible coins the same days. Binance futures cannot be traded from this connection and many of these coins are not listed here, so a pass would need a check of what is left on this venue.

### Cluster 109: `vrp_timing`

Binance's BTC and ETH implied volatility index, last reading of each day, from the archive. Implied less 30-day realised, annualised, above its own 180-day median through the day before: long that coin, half of capital each, at that close. Otherwise flat. A high premium is fear being paid for. Long-side bar. Development to 2025-06-30, holdout to 2026-09-30. First readings mid 2023, 90 days of warm-up. Binance's index is thinner than Deribit's, which does not answer from here.

### Cluster 110: `proxy_gap`

`xyz` COIN, MSTR, HOOD and CRCL against BTC. Each stock's five-day move not explained by BTC at a 60-day beta (limits 0 and 3), in its own 60-day spread, both ending the day before. At 1.5 or more, trade against it for five days, BTC hedging the beta. 20 % of capital per stock. Cost per side 10 bp on the stock and 6.5 bp on BTC. Funding on both. Development to 2026-05-31, holdout 2026-06-01 to 2026-09-30, with a young record. Control: random sides.

### Cluster 111: `xyz_reversal`

Long the worst five-day return and short the best among the 30 largest single stocks on `xyz`, by trailing 30-day median volume. Inverse volatility, 10 % vol. Cost per side 10 bp. Same dates as cluster 110. It has the same survivorship as every other builder market test: delisted markets are missing, and on a reversal book these would be losers bought. Control: random signal.

### Clusters 99 to 111 results (recorded 2026-11-07)

| Sleeve | Development Sharpe | Late / double | Control mean | Holdout Sharpe | Result |
|---|---|---|---|---|---|
| `hl_resid_mom` | 1.11 | 0.96 / 0.91 | -1.44 | 0.28, total +3.13 %, late 0.23, double 0.03 | Fails holdout: 2025 1.30, 2026 -0.43 |
| `hl_low_vol` | 0.86 | 0.73 / 0.76 | -1.07 | 0.06, total -0.01 %, late 0.07, double -0.04 | Fails holdout: 2025 1.32, 2026 -0.75 |
| `hl_pool` | 0.79 | 0.73 / 0.58 | -0.94 | -0.15, total -2.95 %, late -0.05, double -0.45 | Fails holdout: 2025 0.92, 2026 -0.76 |
| `hl_lottery` | 0.70 | 0.60 / 0.58 | -1.17 | locked | Fails development |
| `hl_reversal` | -1.09 | -0.98 / -1.51 | -1.59 | locked | Fails |
| `hl_statarb` | -0.80 | -1.24 / -1.26 | -1.28 | locked | Fails |
| `carry_beta0` | 0.68, plain 1.29 | 0.65 / 0.38 | -1.12 | locked | Fails, and removing beta costs Sharpe |
| `carry_calm` | 1.24, plain 1.29 | 1.06 / 0.89 | -1.23 | locked | Fails: does not beat plain carry |
| `binance_calm` | 0.67, plain 1.05 | 0.64 / 0.31 | -1.46 | locked | Fails, and worse than without the filter |
| `spot_debut` | -0.52 | 0.11 / -0.57 | -0.12 | locked | Fails |
| `vrp_timing` | 1.19, +45.2 % a year, DD 21.7 % | 1.11 / 1.13 | 0.50, sd 0.50 | locked | Fails: under 1.50, the control's mean plus two sd. Mostly the long market |
| `proxy_gap` | -0.47 | -0.08 / -0.65 | -0.74 | locked | Fails, on 76 position changes |
| `xyz_reversal` | -2.24 | -1.67 / -2.82 | -1.28 | locked | Fails |

**Correction to section 14.** It said shorting Binance-only coins loses to squeezes. `binance_calm` tested that directly and removing coins with a recent large rise made Binance's 50 largest worse, 0.67 against 1.05, with the holdout not reached. So the coin list's effect is measured and its reason is not known. Squeezes are not an established explanation. The rule that carry shorts stay on this venue's coins still follows from the measurement.

The list did not rescue the failed signals: each did well in 2025 and lost in 2026, as they did on Binance's list. Over the same holdout dates plain seven-weekday carry on this list made 1.61, as already seen. Not tested, and why: option skew, as the archive's chain summary has no files for 2024. BTC carry at higher margin use, which is a small addition that also has the wrapped token's bridge risk, and funding has compressed.

### Cluster 112: `bn_fade`, replicating `weekend_fade` elsewhere (registered 2026-11-07, before running)

`weekend_fade` is a quarter or so of the stack's return on thin evidence. Binance's perps on the same underlyings have other traders and other prices, so this is an independent check. Firm-wide trial count goes to 110. It is not a new variant to trade, as Binance futures do not answer from this connection, and it says nothing about closed-session variants on `xyz`.

The registered rule on Binance's own 4h closes, among the markets in section 14's list: move from Saturday 00:00 to Sunday 20:00 of 1 % or more, against it from Sunday 20:00 to Monday 04:00, inverse 30-day volatility, $1M trailing median volume. Cost 16 bp a round. Funding is left out, as the only Binance record here is daily and the window is 8 hours, so it should be small against the result. All weekends in the archive.

It **replicates** with a positive mean per weekend, t of at least 1.5, positive when a bar late and at double cost, a random side's mean at or below zero, and at least 20 weekends. Failure lowers confidence in `weekend_fade`, and that would be said plainly. Reported beside it, as readings: `xyz` on the same markets and rule at 17.5 bp, the correlation by weekend, and the signal read on one venue and earned on the other.

### Cluster 112 result: `weekend_fade` does not replicate on Binance

31 weekends, 2026-01-26 to 2026-10-26. +0.356 % a weekend, t 0.96, total +10.95 %, up on 45 %. A bar late +0.041 %, double cost +0.196 %, a random side -0.150 %. It misses on t, the bar of 1.5. It is positive and beats a random side, so this is thin evidence rather than a refutation, and the record is short.

On those shared markets the `xyz` version of the rule makes -0.206 % at 17.5 bp, t -0.80. That cost is above what the book assumes for most of them. The correlation by weekend with Binance is +0.75.

### Where `weekend_fade`'s money came from (a diagnosis, `scripts/fade_where.py`)

The book's own 43 weekends, its own rule and cost, +0.633 % a weekend, split by leg:

| Part | Share of the book | Adds a weekend | t |
|---|---|---|---|
| On Binance too | 52 % | +0.146 % | 1.05 |
| `xyz` only | 48 % | **+0.486 %** | 3.06 |
| 2026-01-26 to 2026-05-31 | 40 % | +0.077 % | 0.60 |
| 2026-06-01 on | 54 % | **+0.468 %** | 2.62 |
| Sold after a rise | 69 % | +0.513 % | 2.61 |
| Bought after a fall | 31 % | +0.120 % | 0.78 |
| Moves of 1 % to 3 % | 87 % | +0.427 % | 2.14 |
| Moves of 3 % to 6 % | 12 % | +0.213 % | 2.55 |
| Moves over 6 % | 2 % | -0.007 % | -0.20 |

Five of 71 names make 45 % of the total. Without the best three weekends, the total is +14.86 % against +30.54 %. The largest gains are on smaller, recently listed `xyz`-only markets, a mean leg net of +1.2 % since June against an assumed cost of 0.19 %. These are also where delisted markets are missing and where a real weekend spread could be well over what is assumed, and the weekday tape does not measure those hours.

This does not change a rule, and it is not a reason to drop or filter these legs: such a filter would be chosen on this table. It lowers how far to trust the fade, and so `full_stack`. `full_stack` with no fade edge was 24.07 % a year, and that is the figure to plan around until the forward record says otherwise. The first real weekend cost, due from 2026-11-08, should be read by market, for the small ones first.

### Cluster 113: read the move on Binance, trade it on `xyz` (run 2026-11-07, seen in part first)

Cluster 112's reading looked good: +0.429 % a weekend at 17.5 bp, t 1.36, against -0.206 % with `xyz`'s own signal. It does not hold up. Without the best three weekends it is +0.083 %, t 0.30, a bar late +0.203 %. When Binance moved 1 %, `xyz` moved the same way 97 % of the time, with a median gap of 0.06 %, so the two signals are nearly one signal and the difference is which few markets cross 1 %. Not added, and it could not trade from this connection: Binance's perp prices are only available here a day later, from the archive. Firm-wide trial count goes to 111.

That 0.06 % does say `xyz`'s weekend prices follow another venue's closely, which is a point for the data.

## 16. Earnings, the Fed, credit, and a sharper carry core (registered 2026-11-07, before running)

The owner asks for more. This round uses data not used before: Nasdaq's earnings calendar with EPS surprises since 2016, Yahoo's daily closes back to 2007 for the 70 `xyz` stocks whose price matches their perp, the Fed's own calendar of scheduled decisions, and the VIX. FRED does not connect from here, so nothing depends on it. Firm-wide trial count goes to 123. Code: `apex/hl_events.py`, data `apex/data/events.py`. Bars as in section 15. Passing earns a forward paper run, not capital.

Stocks and ETFs stand in for `xyz` perps. Cost per side 10 bp, the standard fee plus 1 bp, and 10 % a year of funding on long notional, with shorts receiving nothing. Closes include dividends, which that funding more than covers. **The stock list is today's, so it holds survivors and winners.** The tests are hedged and their controls use the same names on random dates or sides, which removes most of that but not all. Delisted firms are not here.

### Stocks, development 2016-03-01 to 2021-12-31, holdout 2022-01-01 to 2026-09-30

- **Cluster 114: `earn_premium`.** Stocks earn a premium around earnings. Long from the close three sessions before the calendar's date to the close of the session after it, 5 % of capital each, gross capped at 1x, SPY hedging beta at a 60-day lag. $50M a day of trailing median volume at entry. This assumes the date is known three sessions ahead, which is usual but not certain. Long-side bar, with the same spells on random dates.
- **Cluster 115: `pead`.** Drift after a surprise. At the close of the session after the date, with EPS surprise of 5 % or more and a rise over those two sessions, long for 20 sessions. Surprise of -5 % or less with a fall, short. 5 % each, gross capped at 1.5x, SPY hedged. A later event in a stock replaces the earlier. The calendar often gives no time of day, so entry is never earlier than the news could be known. Control: the same events, random side.

### Index timing, ETF dates as in clusters 79 and 80

SPY and QQQ, half each, on or flat, with the long-side bar and the same spells on random dates. Development 2007 to 2018, holdout 2019-01-01 to 2026-09-30.

- **Cluster 116: `fomc_drift`.** Long from the close before a scheduled Fed decision to the close of that day. Unscheduled, cancelled and notation votes are out.
- **Cluster 117: `spy_vrp`.** The VIX less 21-day realised volatility on SPY, above its median over the last year up to the day before: long.
- **Cluster 118: `vix_curve`.** VIX over three-month VIX under 0.90: long.
- **Cluster 119: `credit_timing`.** `HYG` has beaten `IEF` over 20 sessions: long.
- **Cluster 120: `risk_on_btc`.** The same signal, long BTC and ETH half each, weekends carrying Friday's. Long record's dates.

### The carry core, this venue's coins, all seven weekdays, section 15's dates

Each must also beat plain carry on the same dates: 1.29 on development and 1.61 on the holdout, both seen. As carry's dates are seen, a pass only starts a forward comparison.

- **Cluster 121: `carry_spread`.** Scale the book by what its shorts pay over its longs on trailing funding, against the 180-day median up to the day before, limits 0.5 and 1.5.
- **Cluster 122: `hl_har7`.** `carry_har`'s forecast on this list.
- **Cluster 123: `carry_tight`.** Only the 10 most extreme on each side.
- **Cluster 124: `carry_wide`.** The 100 largest rather than 50. This would matter most for capacity.
- **Cluster 125: `venue_blend`.** Signal from the mean of Binance and this venue's funding, not Binance's alone.

### Clusters 116 to 125 results (recorded 2026-11-07; 114 and 115 wait for their data)

| Sleeve | Development Sharpe | Late / double | Control | Holdout Sharpe | Result |
|---|---|---|---|---|---|
| `fomc_drift` | 0.34 | -0.88 / -0.15 | mean -0.59, sd 0.25 | locked | Fails. Strong to 2009, then gone: 2016 -1.55, 2017 -1.35, 2018 -2.58 |
| `spy_vrp` | 0.05 | -0.04 / -0.52 | -0.05, 0.16 | locked | Fails |
| `vix_curve` | -0.11 | -0.09 / -1.02 | -0.15, 0.17 | locked | Fails |
| `credit_timing` | 0.07 | 0.18 / -0.67 | -0.07, 0.19 | locked | Fails |
| `risk_on_btc` | 0.24 | 0.14 / 0.20 | 0.34, 0.31 | locked | Fails |
| `carry_spread` | 1.39, plain 1.29 | 1.31 / 1.06 | -1.32 | 0.67, plain 1.45; late 0.61, double 0.21 | Survives its bar and is below plain on the holdout, so it adds nothing |
| `hl_har7` | 1.51, plain 1.29 | 1.54 / 1.24 | -1.56 | 0.99, plain 1.45; late 1.05, double 0.66 | The same |
| `carry_tight` | 0.11 | 0.15 / -0.09 | -1.27 | locked | Fails |
| **`carry_wide`** | **1.60, plain 1.29** | 1.46 / 1.28 | -1.70 | **1.97, plain 1.45; total +29.06 %, DD 6.4 %; late 1.96, double 1.53** | **Survives and beats plain on both** |
| `venue_blend` | 0.70 | 0.68 / 0.44 | -1.35 | locked | Fails |

### Cluster 126: `carry_wide`, checked on the venue's liquidity, and in the stack (run 2026-11-07, all dates seen)

By size of list, development and holdout Sharpe: 30 names 1.09 and 0.41, 50 names 1.29 and 1.45, 75 names 1.51 and 1.46, 100 names 1.60 and 1.97. At 125 and more, 1.59 and 1.76: the $1M volume floor binds, so the list stops growing at about 97 names. That shape is rising then flat, not one lucky setting, though 100 itself is the best of the holdout row and that figure is a little flattered. It holds 79 names on average, and 44 % of its gross is outside the 50 largest. The median name held trades $5.0M a day and the 10th percentile $1.3M, so its capacity is less than the name suggests, and $1M-a-day coins will not take large orders.

Extra slippage per side on all but the 10 largest, holdout Sharpe, 100 names against 50: none 1.97 and 1.45, 5 bp 1.77 and 1.29, 10 bp 1.58 and 1.13, 20 bp 1.18 and 0.81, 40 bp 0.39 and 0.18. So it stays ahead at every level, and cost does matter.

The stack over its ten months, one book on each list, with the fade, half the fade, and with no fade at all:

| Carry | With fade | Half | None | DD with fade |
|---|---|---|---|---|
| Seven weekdays, 50 names | 74.4 % | 53.4 % | 34.5 % | 5.06 % |
| `carry_wide`, 100 names | 82.0 % | 60.0 % | 40.4 % | 6.03 % |

These ten months were carry's best: Sharpe 2.86 in 2026, against 1.60 on development. "No fade" here means not trading it, which is different from the 24.07 % of cluster 69, where a fade with no edge still paid its costs. The figures are not a forecast.

**Forward rules for `full_stack_w` (registered 2026-11-07, before its first scored day).** Scored beside `full_stack` and `full_stack_7`, with the same 26-week rule and 25 % drawdown limit, no capital and no orders. `pm_core_w` is `pm_core` at 1 with carry on all seven weekdays and 100 names, with a $1M volume floor. The order runner keeps trading the Monday book of 50. None replaces another before all have dates none has seen.

## 17. Prediction markets (registered 2026-11-07, before the first forward score)

The owner asks for prediction markets, across venues and against Hyperliquid. Polymarket and Kalshi do not connect from here, and that is not to be worked around, so they could not be tested. Whether to use them from elsewhere is the owner's legal call. Limitless answers but is very thin, with single-digit volume on most of its markets. Manifold is play money and Metaculus needs an account.

**Hyperliquid has its own.** HIP-4 outcome markets have been on mainnet since May 2026: 296 outcomes on 2026-11-07, of which 92 are binary prices on BTC, ETH, HYPE, ZEC and `xyz` perps, 13 touch contracts, about 140 sports, 16 on IPOs and 3 on policy rates. Fully collateralised, fees zero "during initial testing", Yes and No share one book, and holders of No across a question can redeem early. A binary on a perp can be hedged with that perp on one venue. They keep no candle history, so **nothing here can be backtested**.

What one snapshot showed. There is no free money at the touch: Yes and No are one book, so they always add up, and no strike is out of order. Most binaries are not real markets: a median spread of 85 cents, with the mid at 0.50 meaning nothing. About 30 are real, with spreads of 3 to 8 cents, mainly `xyz` indices and commodities. On a Saturday a plain volatility model sees huge edges in gold and silver, with implied of 6 % and 12 % against 20 % to 48 % realised. Those are wrong: the underlying is shut and its volatility really is that low. So the model has to keep shut hours apart. A few sports questions have Yes bids summing over 1, with 1.0008 the largest, on small size.

Firm-wide trial count goes to 126. Code: `apex/hl_outcomes.py`, recording every 10 minutes while running and at least hourly from the tick. No keys and no orders.

- **Cluster 127: `outcome_fair`.** Binary price contracts only, with touch contracts out as they depend on the path. Two to 168 hours from expiry, spread 8 cents or under, and $100 or more at the touch. Fair value is the chance of finishing above the strike with no drift, using hourly variance over 45 days of that perp's own bars, with Friday 21:00 to Sunday 22:00 UTC and other hours kept apart and each hour to expiry at its own session's variance. Buy Yes at the ask when fair is 5 cents or more above it, buy No at one less the bid when fair is 5 cents or more under the bid. One trade per outcome, the first time it qualifies. Held to expiry, unhedged, paid by the perp's price at the open of the expiry hour. That is not the contract's exact source, so results close to the strike can be scored wrongly either way, and fee is zero as it now is. **CANDIDATE at 200 settled trades with a positive mean and t of at least 2, otherwise FAILED.**
- **Cluster 128: `question_arb`.** A question settles exactly one outcome Yes. Selling Yes on every named outcome for more than 1 in total locks in the excess, at the smallest size on the touch. Recorded per snapshot, once per question a day at its best, and reported as dollars a day. It decides nothing by itself: a figure of a few dollars a day says the gap is real and not worth building for. Selling needs a split or a holding, and how this converts in practice has not been seen on an account. This is locked profit from one book's own quotes, not stale-quote arbitrage against another venue, which stays off the list.

A low-latency trade of very short binaries against the perp is left out on purpose: it is stale-quote arbitrage, and it needs a speed a retail connection does not have.

### Clusters 114 and 115 results

2,359 announcements on 72 names, 2016-01-14 to 2026-11-06. `earn_premium`: Sharpe -0.09, late -0.17, double cost -0.83, control mean -0.87, best 0.37. `pead`: Sharpe 0.01, late -0.04, double cost -0.77, control mean -0.72, best 0.13. Both fail development and their holdouts stay locked. Both beat their controls by more than a control's spread, so there may be something before cost, and at 10 bp a side with long funding it does not pay. No cost assumption is changed after seeing this.

### A fault in the outcome recorder, fixed before any paper trade

The default price feed leaves out builder markets, so the first snapshot, 2026-11-07 02:58 UTC, had a perp price for 55 of 92 price contracts and `outcome_fair` skipped the `xyz` ones, which are the real markets it exists to test. No trade had been entered. Fixed, with a test: each dex a contract uses is now asked for.

## 18. Sharpening `carry_wide` (registered 2026-11-07, before running)

Firm-wide trial count goes to 129. Code: `apex/hl_plus.py`. Section 15's dates, costs and bar. A pass still starts only a forward comparison, as all of carry's dates are seen.

- **Cluster 129: `carry_fill`.** `carry_wide` ranks on Binance's funding, so coins Binance never listed have no signal and sit out. This fills them with this venue's own funding. Must beat `carry_wide` on the same dates.
- **Cluster 130: `carry_daily`.** A forecast of funding decayed fast when late, so the signal may be worth acting on sooner. The whole book's target is rebuilt every close and traded 25 % of the way each day, rather than a seventh rebalanced in full. Must beat `carry_wide` on the same dates.
- **Cluster 131: `hl_spike`.** `funding_spike`, which reached 0.41 on Binance's list, on this venue's 100 largest: Binance's day of funding at 0.20 % or more short for three days, at -0.20 % or less long, BTC hedged, this venue's prices, funding and costs. The usual bar. As an event book on carry's own signal it may overlap with carry, so a pass is reported with its correlation.

### Clusters 129 to 131 results

`carry_fill` 1.06 and `carry_daily` 1.49, against `carry_wide`'s 1.60 on development: both pass the plain bar and neither beats it, so their holdouts stay locked. `hl_spike` -0.48, control mean -0.68. `carry_wide` stays as registered. Filling coins with this venue's own funding made carry worse, which agrees with this venue's funding being the weaker signal since cluster 38.

## 19. Adding to the stack, not only searching (registered 2026-11-07, before running)

The owner wants the stack to grow. Firm-wide trial count goes to 138. Code: `apex/hl_plus.py`, `apex/hl_outcomes.py`. Passing earns a forward paper run, not capital.

### Clusters 132 to 136: more signals on the 100-coin list

Section 18's book and bar. `hl_mom28`, 28-day return skipping the last day. `hl_amihud`, long the 30-day mean of absolute return over volume: illiquid coins. `hl_turnover`, short a week's volume high against its month. `hl_quiet`, short a week's volatility high against its 60 days. `hl_oi_fade`, short 7-day growth in open interest, as in cluster 47 but on this list and all seven weekdays. Open interest ends 2026-04-03, the end of the bulk file, so that one's holdout is shorter.

### Cluster 137: `pm_btc`

Wrapped BTC counted at 50 % under portfolio margin on 2026-11-07. `pm_hype`'s rule on BTC, one unit per unit of capital and no borrowing, with a forced resize at +100 % as the documentation describes. It has the bridge risk of the wrapped token and that is not priced. From 2025-02-14, too short for the usual split: above 8 % a year to 2025-12-31 and above 6 % to 2026-09-30, positive with funding halved and at double cost. Spot takes its full cash, so inside a levered stack it would borrow at 5 %, which is most of what it earns unless funding is high. It is reported alone first.

### Cluster 138: `full_stack_max`, the sleeves summed

What the owner has asked for since the start: returns that add, with more exposure. `full_stack_w` plus `ts_trend`, `xs_ml_net` and the macro perp book at 0.5 and 1.0 of each, each at its own volatility. All three have weak records: the first has Sharpe 0.3 to 0.7, the second 0.64 on a holdout it had partly seen, and the third failed alone at 0.62. Reported with correlations and with half and no fade. All dates seen.

**Forward rule, registered before its first day:** whatever this shows, `full_stack_max` at 1.0 of each scores forward beside the others, no capital, no orders, on the 26-week rule and a 25 % drawdown limit. It uses the forward records of the three added books, and a book with no record that day adds nothing. So it can be judged on dates nobody has seen. A wide margin use is expected, and it has not been measured on an account.

### Cluster 139: `maker_edge`, who earns in the outcome markets

Fees are zero and spreads are wide, so market making could be a sleeve in its own right, and these books have few makers. The free trade feed gives every print. Recorded from 2026-11-07 for every outcome. At settlement, what the resting side of each print made: the price less the payoff when the taker bought, the payoff less the price when the taker sold. Reported per dollar traded and by class: price, touch, sports, other. **CANDIDATE at 500 settled trades over 30 outcomes, with a positive rate and t of at least 2 across outcomes, otherwise FAILED.**

This is an upper limit. It does not know a new maker's place in the queue, and it is unhedged. Settlement is read from the books: an outcome gone from the latest snapshot, whose last mid had reached 0.9 or 0.1. A CANDIDATE earns a paper quoting test, not capital.

### Cluster 140: idle cash

Every test so far has idle capital earning nothing. On 2026-11-07 Hyperliquid paid 3.22 % a year on USDC, with $632M supplied and 72 % used. `full_stack`'s estimated margin use is 41 % to 71 %, which leaves 29 % to 59 % idle, so about +0.9 % to +1.9 % a year at today's rate. This is an estimate from one day's rate, as there is no history here, and cash needed for margin may not be free to lend, which only an account can show. It is not added to any figure. Forward rule: the rate is recorded with the borrow rate each scoring day.

### Clusters 132 to 138 results

Section 18's bar, development: `hl_mom28` 0.00, `hl_amihud` -1.17, `hl_turnover` -2.75, `hl_quiet` -1.46, `hl_oi_fade` -0.60. All fail, and their holdouts stay locked. `hl_turnover` is under its control's mean of -1.62, by a little over one control spread. That is not enough to justify trying its opposite, and it is not tried.

`pm_btc`: +9.3 % a year to 2025-12-31, +2.4 % after it, funding halved +2.3 %, double cost +4.6 %, DD 1.55 %. **Fails** on its later dates, which are under cash. As with `x_carry`, BTC's funding has compressed, and this adds to that warning for the core.

`full_stack_max`, ten months, all dates seen:

| Adding | A year | Sharpe | Max DD | Worst day |
|---|---|---|---|---|
| Nothing, `full_stack_w` | 82.0 % | 4.05 | 6.03 % | -3.75 % |
| 0.5 of each | 91.2 % | 3.65 | 6.43 % | -3.75 % |
| 1.0 of each | 99.5 % | 2.99 | 9.55 % | -3.75 % |
| 1.0 of each, half the fade | 75.5 % | 2.62 | 9.63 % | |
| 1.0 of each, no fade | 53.9 % | 2.09 | 9.71 % | |

Each on these dates, Sharpe and return a year before compounding: `ts_trend` 0.77 and 8.0 %, `xs_ml_net` 0.37 and 4.1 %, macro -0.15 and -1.1 %. Correlation with the core: trend 0.31, ML 0.08, macro -0.08. So returns do add, and Sharpe falls as each weaker book is added. `ts_trend` carries most of the gain and macro subtracts on these dates. It stays in the forward book, as that rule was registered before this table was read. Its margin use has not been measured, and at this much exposure that is the first question an account must answer.

Cluster 139 and 140 are forward records, with nothing to report yet.

## 20. Can the stack be held, and what would hurt it (measured 2026-11-07)

`python -m apex.hl_hold margin|capacity|crash`. Measurements on seen dates, with today's leverage limits. No rule changes and no trial is added. These do not replace an account.

**Margin.** The venue limits 131 main-venue perps to 3x and 63 to 5x, so earlier use of one assumed leverage was too kind. Median gross on capital: carry on 50 names 0.85, on 100 names 1.05, trend 0.26, ML 0.54, macro 0.67. As a share of what the book's HYPE can back at 65 %, with HYPE held on 96 % of days:

| Book | Median | 95th | Peak | Days over 1 | Peak at maintenance |
|---|---|---|---|---|---|
| `full_stack` | 0.34 | 0.50 | 0.56 | 0 % | 0.28 |
| `full_stack_w` | 0.45 | 0.60 | 0.68 | 0 % | 0.34 |
| `full_stack_max` | 0.76 | 0.93 | 1.05 | 2.6 % | 0.53 |

So on this model the first two fit and `full_stack_max` is tight, and would need trimming on its fullest days. It rests on assumptions an account must test: that portfolio margin treats these books as modelled, that builder markets can use that room, and that no tier cuts leverage at size.

**Capacity.** The square-root rule, a day's volatility times the root of the share of a day's volume, on the carry book and on the fade at a weekend depth assumed to be a fifth of a day's volume. Set against the measured tape it is on the high side at small size. `full_stack_w`, then without the fade:

| Capital | Carry cost a year | Fade cost a weekend | `full_stack_w` | Without the fade |
|---|---|---|---|---|
| $10k | 0.67 % | 0.08 % | 73.8 % | 39.5 % |
| $100k | 2.13 % | 0.26 % | 57.4 % | 37.4 % |
| $1M | 6.73 % | 0.84 % | 15.0 % | 31.3 % |
| $10M | 21.28 % | 2.58 % | -56.6 % | 13.5 % |
| $50M | 47.59 % | 4.31 % | -85.1 % | -12.8 % |

So this is a book for a small account. The fade stops paying somewhere between $100k and $1M, and the HYPE hedge's own limit, measured at $250k to $500k for a one-sweep build, comes first.

**Crash.** Shocks to the positions held on each day from 2025-07-01 to 2026-09-30, carry on 100 names, worst day, then with trend:

| Shock | Carry | With trend |
|---|---|---|
| Market -30 % | -4.31 % | -7.99 % |
| Market +50 % | -8.48 % | -22.88 % |
| 5 largest shorts +50 % | -15.41 % | -18.38 % |
| 5 largest shorts +100 % | -30.82 % | -36.77 % |
| **Largest short +300 %** | **-50.51 %** | -50.51 % |

The actual worst day of ten months was -3.74 %, of which -2.66 % was the fade. So the record understates this. A short rising 300 % in a day is rare and has happened on this venue. A real liquidation may stop it sooner or may not, and that is not modelled.

### Cluster 141: `carry_cap` (registered 2026-11-07, before running)

No position in the carry book past 5 % of capital after its vol scale, with what is cut not moved elsewhere. Firm-wide trial count goes to 139. It passes if Sharpe stays within 0.2 of `carry_wide` on both development and holdout, is positive late and at double cost on the holdout, and at least halves the loss from the largest short rising 300 %. As a risk rule it is judged on what it costs, not on beating anything. If it passes it scores forward beside the rest.

### A watch on funding

Carry and the HYPE sleeve both live on funding. `x_carry` and `pm_btc` both show it shrinking. Each scoring run now records the book's 30-day carry spread against its 180-day median, and HYPE's 30-day rate, and status raises an alert when the spread is under half its usual level or HYPE's rate is under 5.5 %. It changes no position.

### Cluster 141 result: `carry_cap` passes, and it is close to free

No coin past 5 % of capital. Development 1.52 against 1.60, holdout 1.96 against 1.97, late 1.93, double cost 1.52. On the holdout +22.3 % a year against +22.6 %, DD 6.52 % against 6.4 %. The largest position before the cap had a median of 5.6 % and reached 16.8 %.

| Shock, worst day | Uncapped | Capped |
|---|---|---|
| Largest short +300 % | -50.51 % | -15.00 % |
| 5 largest shorts +100 % | -30.82 % | -23.70 % |
| 5 largest shorts +50 % | -15.41 % | -11.85 % |

**Forward rule, registered before its first day:** `full_stack_c`, which is `full_stack_w` with this cap, scores beside the rest on the 26-week rule and a 25 % drawdown limit. No capital and no orders. If real money is ever considered, this cap comes with it: a book without it should not be sized on its backtest's drawdown, as that drawdown never met this shock.

**Capacity, with sizes between.** `full_stack_w`, then without the fade: $50k 64.3 % and 38.3 %, $250k 44.7 % and 35.8 %, $500k 31.6 % and 33.9 %, $2.5M -12.1 % and 26.2 %. So on this model the fade stops paying at about $500k.

### What runs where

`scripts/install_outcomes_task.ps1` registers the outcome recorders as scheduled tasks. It has not been run: installing them was refused by this session's permission check, and it is for the owner to run. Until then they run only as long as this session, and the hourly tick still takes a snapshot. Status alerts if the trade feed or the snapshots stop.

## 21. A runner for the capped book, and three more (registered 2026-11-07, before running)

**Runner.** `full_stack_c` now has its own paper runner, `state/hl_core_exec/stack_c`, through `apex/live/stack_exec.py` with no other venue. Scoring writes its targets each run, sized for the coming day and capped per coin. Its first trade waits for the first scoring run to write them. As with the other runner, the evidence is the scored record, and the fills are simulated at a flat cost. What it shows is whether 100 coins can be run hour by hour without fault.

Firm-wide trial count goes to 142. Code: `apex/hl_plus.py`. Section 18's bar and dates, and every book capped at 5 % a coin.

- **Cluster 142: `hl_trend100`.** Trend carries most of what `full_stack_max` adds. This is the same rule on the 100-coin list with a $1M floor. Must beat the trend rule on the 50-coin list.
- **Cluster 143: `carry_agree`.** Carry's largest losses are shorts that keep rising. This keeps only the legs the coin's own trend supports: short a falling coin, long a rising one. Fewer legs and the two sides need not balance, so it can carry market exposure. Must beat `carry_cap`.
- **Cluster 144: `carry_seasoned`.** Only coins with 90 days of prices here, since new listings are where violent moves are most common. Must beat `carry_cap`.

### Clusters 142 to 144 results

| Sleeve | Development | Must beat | Late / double | Holdout | Result |
|---|---|---|---|---|---|
| `hl_trend100` | 0.94 | 0.90, trend on 50 coins | 0.40 / 0.83 | 0.48, total +5.85 %, late 0.38, double 0.31 | Fails: under 0.5, though above the 50-coin rule's 0.40 |
| `carry_agree` | 0.89 | 1.52, `carry_cap` | 0.83 / 0.79 | locked | Fails: dropping shorts on rising coins gave up more than it saved |
| `carry_seasoned` | 1.03 | 1.52, `carry_cap` | 0.87 / 0.67 | locked | Fails: new coins are not where this book loses |

The 50-coin trend rule's holdout Sharpe of 0.40 on this venue's list is lower than the 0.77 that the Binance-list trend book showed over `full_stack_max`'s ten months. The forward book uses this venue's list, so the +8.0 % a year it was credited with in cluster 138 is likely too high.

The capped book's two filters both made carry worse, as did every earlier attempt to remove carry's risky coins: `carry_calm`, `binance_calm`, `carry_tight`. So capping size has worked where removing names has not. Failure testing of the margin, capacity, crash, cap, funding watch and runner code: 23 faults put in a throwaway copy, a clean copy passing first, and all 23 caught.

## 22. Size, not selection, and token unlocks (registered 2026-11-07, before running)

Capping size worked and removing names has failed five times, so this round works on size. It adds one new source of data. Firm-wide trial count goes to 147. Code: `apex/hl_size.py`, data `apex/data/unlocks.py`. Passing earns a forward paper run, not capital.

- **Cluster 145: `carry_rank`.** Positions in proportion to funding rank across the whole list, rather than its top and bottom thirds. Capped, 100 coins, seven weekdays. Must beat `carry_cap` on development.
- **Cluster 146: `carry_blend`.** The mean rank of trailing funding over 3, 7, 14 and 30 days, so no single horizon's luck decides the book, as staggering did for weekdays. Must beat `carry_cap`.
- **Cluster 147: `hype_dynamic`.** The HYPE sleeve's rule, with an extra borrowed unit when 7-day funding is 15 % a year or more, until it falls under 10 %. Borrowing costs 5 %, so this holds more when it pays and shrinks by itself as funding compresses, which a fixed `L` 2 does not. From 2024-12, all seen, so no holdout. It passes at 2 points a year or more above one unit, with Sharpe at least as high, and positive with borrowing at 10 % and with funding halved. It also adds collateral, so it would give the rest of the book more room.
- **Cluster 148: carry at more volatility.** The margin replay shows `full_stack_c` using about half its room, so carry at 15 %, 20 % and 30 % volatility, keeping the cap of 5 % a coin, with impact at $100k, margin use and the crash shocks. A measurement, all seen. **Forward rule, registered before the result:** `full_stack_c2`, carry at 20 % volatility, scores beside the rest on the 26-week rule and a 25 % drawdown limit, whatever this shows, no capital and no orders.
- **Cluster 149: `unlock_short`.** DefiLlama's public unlock schedules, 321 tokens before cleaning, with allocations the project holds back left out. Minus the growth in unlocked tokens over the next 14 days: short what is about to reach insiders and investors, long what is not. The 100 most liquid perps of the long record that have a schedule, seven weekdays, 10 % vol, cluster 57's dates and bar. A flaw a pass must answer: these are today's schedules, and one revised later shows its later form, which is look-ahead. Coins are matched by symbol through CoinGecko.

### Clusters 145 to 149 results

| Sleeve | Result |
|---|---|
| `carry_rank` | 1.24 against `carry_cap`'s 1.52. Fails |
| `carry_blend` | 1.08 against 1.52. Fails |
| `hype_dynamic` | +31.3 % a year against +19.4 % for one unit and +35.7 % for two always. Sharpe 6.19 against 7.55, so it fails. 2026 +7.1 % against +7.6 %: in the present low funding the extra unit adds nothing |
| **`unlock_short`** | **Development 0.82, control -1.97. Holdout 1.46, total +30.02 %, DD 12.1 %, late 1.42, double cost 1.17, by year 2025 1.91 and 2026 0.92. SURVIVES.** DSR 0.51 at 147 trials, so it misses the top gates |

Carry at more volatility, 5 % a coin, impact at $100k, ten months, seen dates:

| Carry vol | Stack | Sharpe | DD | No fade | Carry on the holdout | Use, median and peak |
|---|---|---|---|---|---|---|
| 10 % | 78.2 % | 3.92 | 6.04 % | 37.5 % | 19.8 %, 1.76 | 0.45, 0.67 |
| 15 % | 93.6 % | 3.58 | 7.82 % | 49.5 % | 26.6 %, 1.61 | 0.59, 0.82 |
| 20 % | 109.6 % | 3.37 | 9.59 % | 61.8 % | 32.8 %, 1.53 | 0.71, 0.96 |
| 30 % | 114.5 % | 2.81 | 12.66 % | 65.7 % | 32.7 %, 1.17 | 0.88, 1.18 |

The cap binds by 30 %, so return stops growing with volatility, and that level no longer fits. The largest short rising 300 % stays at -15.0 % at every level, and five of them rising 100 % at about -25 %.

### What was done to break `unlock_short`, after its holdout

- Not the market: correlation -0.06. Net notional about +0.02 on a gross of 0.2.
- Not another name for what failed: its rank correlation is -0.20 with volatility and -0.01 with funding.
- The earning side moved: on development the longs earned, +4.3 % a year in the raw book, and on the holdout the shorts did, +3.6 %. So this is one reason to doubt a clean story of insider selling.
- Younger coins are shorted more, 514 days of age against 640.
- Look-ahead: DefiLlama shows today's schedule, and a schedule revised since would flatter this. Using only the last 30 days of unlocks carried forward, so no future schedule is read at all, gives 0.94 and 1.04. So most of it survives without the suspect part. It is also true that going forward, the published schedule is exactly what would be known.
- This venue's coins, capped, about 58 names a day: 1.77 on development and 0.60 on the holdout, by year 2023 1.14, 2024 1.81, 2025 0.73, 2026 1.15. It is weaker here than on the wider Binance list, and it survives.
- Correlation with `carry_cap` on the holdout -0.12. Adding half of it gives Sharpe 2.12 and 23.8 % a year, a whole unit 1.94 and 26.9 %, against 1.96 and 20.7 % alone.
- Coins are matched by symbol today, so a reused ticker could be wrong.

### Clusters 150 to 152 (registered 2026-11-07, before running, and after seeing `unlock_short`)

Firm-wide trial count goes to 150.

- **Cluster 150: the unlock book in the stack.** On this venue's list, capped at 5 % a coin, netted with carry, added at 0.5 and 1.0 to carry at 10 % and 20 % vol, with margin and the crash shock. **Forward rule, registered before the result:** `unlock_hl` scores alone, and `full_stack_u`, `full_stack_c` plus one whole unit of it, scores beside the rest on the 26-week rule and a 25 % drawdown limit, whatever this shows. No capital and no orders. The schedules are refreshed weekly.
- **Cluster 151: `unlock_insider`.** Only allocations DefiLlama labels as insiders and private sale. It must beat `unlock_short` on development.
- **Cluster 152: `unlock_30`.** A 30-day horizon. It must beat `unlock_short` on development.

### Clusters 150 to 152 results

The unlock book in the stack, on this venue's coins, ten months, seen dates, with the cap after netting so a coin in both books counts once:

| Carry vol, unlock share | Stack | Sharpe | DD | No fade | At $100k with carry impact | Use, median and peak |
|---|---|---|---|---|---|---|
| 10 %, none | 82.0 % | 4.06 | 5.97 % | 40.5 % | 78.2 % | 0.45, 0.67 |
| 10 %, 0.5 | 92.8 % | 4.32 | 5.74 % | 48.9 % | 88.0 % | 0.47, 0.69 |
| 10 %, 1.0 | 100.8 % | 4.17 | 8.01 % | 55.1 % | 94.1 % | 0.55, 0.79 |
| 20 %, none | 121.8 % | 3.62 | 9.41 % | 71.2 % | 109.6 % | 0.71, 0.96 |
| 20 %, 0.5 | 128.8 % | 3.85 | 9.19 % | 76.7 % | 115.8 % | 0.71, 0.97 |
| 20 %, 1.0 | 125.8 % | 3.75 | 9.06 % | 74.5 % | 112.0 % | 0.72, 1.00 |

Half a unit raises return and Sharpe and lowers the drawdown, which is what a truly separate source does. At 20 % carry the cap binds on more coins, so return stops growing past half a unit. The largest short rising 300 % stays at -15.0 % in every row. Without netting and the cap after it, it was -30 %, so the forward books must add this rule before any real use.

`unlock_insider`: development 0.73 against 0.82. Fails. That counts against the simple story of insiders selling into unlocks, as does the earning side moving between periods. So the effect is measured and its reason is not known.

`unlock_30`: development 1.28 against 0.82, control -1.99. **Holdout 1.50, total +29.84 %, DD 8.0 %, late 1.44, double cost 1.34, by year 2025 1.95 and 2026 0.96. SURVIVES, DSR 0.53.** Against the 14-day book's 1.46 on the same dates.

On this venue's coins, capped: **1.80 on development and 1.45 on the holdout**, against 1.77 and 0.60 at 14 days. By year 2023 -2.87 on a thin first stretch, 2024 1.95, 2025 2.07, 2026 1.02. Correlation with `carry_cap` on the holdout -0.15. With the last 30 days of unlocks carried forward, so no future schedule is read, Binance's list gives 0.94 and 1.04. In the stack at 0.5, 90.8 %, Sharpe 4.30, DD 6.03 %; at 1.0, 97.4 %, 4.13, 6.33 %.

**Forward rule, registered before its first day:** `unlock_30_hl` scores alone, and `full_stack_u30`, `full_stack_c` plus one whole unit of it, scores beside the rest, on the same rules as `full_stack_u`. No capital and no orders. These forward books simply add the returns, without the cap after netting.

This is the first new source of return in the record that is not carry, HYPE or the fade, and it has survived every check tried. Its DSR at 150 trials is 0.53, so it does not pass the top gates, and its first real test is forward. Failure testing of this round's code: faults put in a throwaway copy with a clean copy passing first.

## 23. What tokens earn and owe, and the books working as one (registered 2026-11-07, before running)

Unlocks paid because they use data about the token rather than its price. DefiLlama's public API also gives daily fees, revenue and revenue paid to token holders, and each chain's stablecoin supply. With unlock schedules this gives a rough market value, so a yield, which crypto rarely has. Firm-wide trial count goes to 157. Code: `apex/hl_onchain.py`, data `apex/data/fees.py`. Passing earns a forward paper run, not capital.

Clusters 153 to 157 use `unlock_short`'s book and bar: the 100 most liquid perps of the long record with a signal, all seven weekdays, 10 % vol, cluster 57's dates. Each also reports this venue's coins, capped, as a reading. Flow data is read a day late, as it is reported after the day it covers. A protocol's history can be restated, and tokens are matched by symbol today. These are look-back flaws a pass must answer.

- **Cluster 153: `low_float`.** The share of eventual supply already unlocked. Long the most, short the least: the small float with much still to come.
- **Cluster 154: `holder_yield`.** A month of revenue paid to token holders, over unlocked tokens times price. Long the highest. No record means no signal.
- **Cluster 155: `revenue_yield`.** The same with protocol revenue, which more tokens have.
- **Cluster 156: `fee_growth`.** A month's fees against the month before, less the token's own move: the business is growing faster than the price.
- **Cluster 157: `chain_flow`.** Two weeks' growth in a chain's stablecoin supply, on its gas token. Few coins.

The owner asks for the books to work together, not just side by side. Clusters 158 and 159 are carry and `unlock_30` on this venue's coins, all capped, with section 15's dates, reported against each alone and against the two simply netted. All these dates have been seen by both. Each must beat "both books, netted" on holdout Sharpe, without giving up return. So a pass starts a forward run only.

- **Cluster 158: `composite`.** One score, the mean of the two ranks, and one book of its top and bottom thirds, so a trade the two signals disagree on is never put on. Reported at 10 % vol and at twice the scale, about the risk of the two books.
- **Cluster 159: `smart_mix`.** Carry's share of risk from what it offers against its last half year, between 0.5 and 1.5, with the unlock book taking the rest of 2. It moves risk away from carry as funding shrinks, the risk that `pm_btc` and `x_carry` both show. `carry_spread` tried this alone and failed, so it may do no better.

### Clusters 153 to 159 results

| Sleeve | Development | Late / double | Control mean | Holdout | Result |
|---|---|---|---|---|---|
| `low_float` | 0.78 | 0.78 / 0.68 | -1.82 | 0.86, total +15.90 %, DD 16.8 %, late 0.78, double 0.75 | Survives. On this venue's coins 1.80 and 0.79 |
| `holder_yield` | no book | | | locked | Fails: 5 to 14 coins, too few to form one on development |
| `revenue_yield` | 0.02 | -0.08 / -0.07 | -1.46 | locked | Fails, and -1.18 on this venue's coins |
| `fee_growth` | -0.96 | -1.08 / -1.26 | -1.59 | locked | Fails, and -1.77 on this venue's coins |
| `chain_flow` | -0.52 | -0.67 / -0.77 | -0.98 | locked | Fails on the registered list. It shows 2.06 on this venue's coins on development, a reading on few coins that is not acted on |

Supply paid and earnings did not: what a token is about to issue says more than what its protocol earns. `low_float` is largely the same bet as `unlock_30`, with correlation 0.68 on the holdout and a signal rank correlation of 0.59. Adding it to the two books lowers holdout Sharpe, 2.59 to 2.28 at half and 2.03 at a whole unit, for about a point of return. It stays out of the stack, and is not scored forward. A book passing its bar is not a reason to add it.

On this venue's coins, all capped, cap after netting:

| Book | Development | Holdout | Holdout a year | Vol | DD | Traded a year |
|---|---|---|---|---|---|---|
| `carry_cap` | 1.52 | 1.96 | +20.7 % | 10.6 % | 6.52 % | 46.0x |
| `unlock_30` | 1.80 | 1.45 | +14.8 % | 10.2 % | 10.50 % | 14.2x |
| **Both, netted** | **2.14** | **2.59** | **+34.4 %** | 13.3 % | **5.25 %** | 49.8x |
| `composite` at 10 % vol | 1.74 | 2.66 | +27.6 % | 10.4 % | 3.43 % | 45.4x |
| `composite` at twice the scale | 1.41 | 2.50 | +49.4 % | 19.7 % | 6.96 % | 79.0x |
| `smart_mix` | 2.05 | 2.62 | +38.5 % | 14.7 % | 5.62 % | 60.7x |

The two books at -0.15 correlation are what lift this. Trading the sum takes barely more than carry alone, 49.8x against 46.0x, as opposite trades cancel. Against the bar of beating "both, netted" on holdout Sharpe without giving up return: `composite` fails, higher Sharpe at 10 % with less return, and lower Sharpe at twice the scale. `smart_mix` passes, 2.62 and +38.5 % against 2.59 and +34.4 %, on a development Sharpe a little lower at 2.05 against 2.14. That is a small margin on seen dates, and it is taken no further than a forward run.

### Cluster 160: the netted book in the stack (registered 2026-11-07, before running)

Carry and `unlock_30` as one book, and `smart_mix`, with HYPE and the fade, at no impact and at $100k and $500k, with margin and the crash shocks. A measurement. Firm-wide trial count goes to 158.

**Forward rules, registered before the first day and whatever this shows:** `pm_core_n`, `full_stack_n`, `pm_core_m` and `full_stack_m` score on the 26-week rule and a 25 % drawdown limit, no capital and no orders. `full_stack_n` also gets its own paper runner, `state/hl_core_exec/stack_n`, which trades the netted book as one, with the cap on what is held.

### Cluster 160 result

With HYPE and the fade, ten months, seen dates, cost is the square-root impact on the book's own trades. **The fade's own impact is not charged in this table**, and section 20 found it stops paying near $500k, so at that size read the no-fade column.

| Book | Capital | Stack | Sharpe | DD | Half fade | No fade | Use, median and peak |
|---|---|---|---|---|---|---|---|
| `carry_cap` | none charged | 82.0 % | 4.06 | 5.97 % | 60.1 % | 40.5 % | 0.45, 0.67 |
| `carry_cap` | $100k | 78.2 % | 3.92 | 6.04 % | 56.8 % | 37.5 % | |
| `carry_cap` | $500k | 73.7 % | 3.74 | 6.12 % | 52.7 % | 34.0 % | |
| **Netted** | none charged | 97.4 % | 4.13 | 6.33 % | 73.7 % | 52.4 % | 0.50, 0.75 |
| **Netted** | $100k | 92.6 % | 3.98 | 6.50 % | 69.4 % | 48.7 % | |
| **Netted** | $500k | 86.7 % | 3.79 | 6.69 % | 64.3 % | 44.2 % | |
| `smart_mix` | none charged | 102.7 % | 3.92 | 6.26 % | 78.4 % | 56.6 % | 0.54, 0.80 |
| `smart_mix` | $100k | 96.7 % | 3.75 | 6.42 % | 73.1 % | 51.9 % | |
| `smart_mix` | $500k | 89.4 % | 3.55 | 6.78 % | 66.7 % | 46.4 % | |

The largest short rising 300 % costs -15.0 % in each. The netted book makes more with hardly more margin, 0.50 against 0.45, and its worst day is better, -3.30 % against -3.75 %. These months were carry's best.

### The forward wiring on real data, and the netted idea in the worst of crypto (2026-11-07)

`score_stagger`, `score_net`, `score_unlock` and `funding_watch` were run on the venue's recorded data in a scratch folder, not state: no fault. The netted runner's file holds 78 coins, gross 1.43, largest 5.0 %. The funding watch reads a carry spread of 13.2 % a year against a usual 15.2 %, and HYPE at 12.1 %, not low.

The same idea on Binance's list, which reaches back through 2022. This is harsher than the venue's list. Sharpe and return before compounding:

| Year | Carry | Unlock | Netted |
|---|---|---|---|
| 2022 | -1.46, -15.5 % | -0.17, -1.7 % | -0.65, -9.4 % |
| 2023 | 1.20, +12.5 % | 1.46, +15.2 % | 1.58, +27.2 % |
| 2024 | 2.24, +25.3 % | 2.29, +22.4 % | 2.59, +39.9 % |
| 2025 | 0.93, +9.0 % | 1.84, +17.5 % | 1.84, +26.0 % |
| 2026 | 0.09, +1.0 % | 0.96, +10.1 % | 0.74, +10.4 % |

Whole record: 1.34 with a drop of 17.58 %, from 2022-04-21 to 2022-11-07, back by 2023-05-21. Months positive 67 %, worst month -10.61 %, worst day -4.92 %. In named stretches the netted book made: Luna -2.16 %, 3AC -2.03 %, FTX +1.53 %, March 2023 +3.13 %, August 2024 -1.07 %, October 2025 -0.20 %. It held up in market falls, with a correlation of -0.18 with the market. So its worst was a slow bleed in 2022 rather than a crash, and a real drawdown is likely to be well over the 5 % to 7 % that the venue's two years show.

## 24. Sharper supply signals, hacks, sectors and size (registered 2026-11-07, before running)

Firm-wide trial count goes to 164. Code: `apex/hl_supply.py`. The book and bar of `unlock_30`: the 100 most liquid perps of the long record, all seven weekdays, 10 % vol, cluster 57's dates, and each reports this venue's coins, capped, as a reading.

- **Cluster 161: `unlock_usd`.** The dollars unlocking in the next 30 days over a month's mean daily volume: how many days of trading the coming supply is. Must beat `unlock_30` on development.
- **Cluster 162: `unlock_ex_insider`.** Everything but the team and private investors, since insiders alone failed. Must beat `unlock_30`.
- **Cluster 163: `unlock_cliff`.** Only the largest single day of unlocking in the next 30, against what is unlocked now. Must beat `unlock_30`.
- **Cluster 164: `sector_mom`.** Each sector's 28-day return skipping the last day, among coins that may be traded, with CoinGecko's sector lists as they are today, the 60 largest with a $1B market value and sectors with 5 or more coins trading. Membership is today's, a look-back flaw.
- **Cluster 165: `mcap_size`.** Long the smallest by unlocked tokens at the price, short the largest.
- **Cluster 166: `hack_short`.** Short the coin a day after a hack of $1M or more, for 14 days, fixed risk per position and a BTC hedge, as in `funding_spike`. Needs at least 20 events on development. Control: the same counts on random coins.

### Clusters 161 to 166 results: all fail, and `unlock_30` stands

| Sleeve | Development, against `unlock_30`'s 1.28 where it applies | Late / double | Control mean | Venue's coins, development |
|---|---|---|---|---|
| `unlock_usd` | 0.14 | 0.11 / -0.03 | -1.90 | 0.89 |
| `unlock_ex_insider` | 0.86 | 0.88 / 0.73 | -1.99 | 1.04 |
| `unlock_cliff` | 1.08 | 1.08 / 0.94 | -1.98 | 1.84 |
| `sector_mom` | -0.10 | -0.05 / -0.57 | -2.42 | -0.43 |
| `mcap_size` | -1.55 | -1.60 / -1.64 | -1.64 | -1.68 |
| `hack_short` | -0.03 on 7 events, under the 20 required | 0.19 / -0.10 | 0.42 | not run |

All holdouts stay locked. Deviation from the rule: CoinGecko's free limit gave 48 of the 60 sectors named, and it fails on those.

What this says about unlocks: in dollars against volume the effect nearly goes, 0.14, so it does not look like simple selling pressure. Insiders alone made 0.73 and everyone else 0.86, both under the whole at 1.28. The whole is what works, and what predicts is growth in supply as a percentage. The reason remains unknown.

## 25. The unlock curve, and timing the market (registered 2026-11-07, before running)

Firm-wide trial count goes to 170. Code: `apex/hl_supply.py`. Spot ETF flow sites refuse this connection, which is left alone.

- **Clusters 167 to 169: `unlock_60`, `unlock_90`, `unlock_blend`.** `unlock_30` at longer horizons, and the mean rank over 14, 30, 60 and 90 days. Each must beat `unlock_30` on development. Longer horizons trade less. Reported on this venue's coins too.

Three long-only timing rules, BTC and ETH half each at 1x or flat, long-side bar, the same spells on random dates, the long record's dates. The market's own drift is what they must beat, and most such rules have not (`stable_flow`, `vrp_timing`, `credit_timing`).

- **Cluster 170: `market_unlock`.** All coming 30-day unlocks among the 100 most liquid, in dollars over their value, under its own 180-day median up to the day before: long while supply is unusually light.
- **Cluster 171: `fear_buy`.** The Fear and Greed index at 25 or under: long, until it is back to 50.
- **Cluster 172: `hash_ribbon`.** The 30-day hashrate mean crosses over the 60-day, as miners who shut off return: long for 60 days, a day late.

### Clusters 167 to 172 on development, and a choice fixed before any holdout opens

`unlock_60` 1.55, `unlock_blend` 1.44 and `unlock_90` 1.30 all beat `unlock_30`'s 1.28. `market_unlock` -0.20, `fear_buy` 0.06 and `hash_ribbon` 0.45 all fall under the market's own drift at random dates, and fail.

**Registered before opening the three holdouts:** if `unlock_blend` survives, it is the version that goes forward beside `unlock_30`, because it has no single horizon's luck in it, even if `unlock_60` then looks better. Otherwise nothing changes. Each horizon's holdout is opened once and reported.

### A fault found in the loader, and clusters 167 to 169 corrected

The first read of these holdouts had a fault: the schedule loader stopped 40 days past the panel, so `unlock_60` and `unlock_90` had no signal at the end of the record, and the blend lost those horizons there. It would have broken them in forward scoring too, where the end of the panel is today. This was found on reading the first results, and is fixed with a test. So these are a second look at the same dates, and development moved little. The first read showed 1.62, 1.79 and 1.57. Corrected:

| Book | Development | Holdout | Total | DD | Late / double | 2025, 2026 | DSR |
|---|---|---|---|---|---|---|---|
| `unlock_30` | 1.28 | 1.50 | +29.84 % | 8.0 % | 1.44 / 1.34 | 1.95, 0.96 | 0.53 |
| `unlock_60` | 1.55 | 1.67 | +34.04 % | 8.6 % | 1.58 / 1.53 | 1.98, 1.31 | 0.60 |
| `unlock_90` | 1.30 | 1.67 | +33.89 % | 8.1 % | 1.60 / 1.55 | 2.16, 1.10 | 0.60 |
| `unlock_blend` | 1.44 | 1.58 | +31.69 % | 9.6 % | 1.53 / 1.41 | 2.01, 1.09 | 0.56 |

On this venue's coins, capped, and netted with carry, then with HYPE and the fade over ten months, no impact:

| Book | Alone: development, holdout | Netted: development, holdout, a year, DD | Stack | No fade | Use, peak |
|---|---|---|---|---|---|
| 14 days | 1.77, 0.60 | 2.27, 2.00, +27.0 %, 7.73 % | 100.8 % | 55.1 % | 0.79 |
| 30 days | 1.80, 1.45 | 2.14, 2.59, +34.4 %, 5.25 % | 97.4 % | 52.4 % | 0.75 |
| 60 days | 1.63, 1.49 | 2.10, 2.53, +33.7 %, 4.74 % | 96.2 % | 51.5 % | 0.76 |
| **90 days** | **1.86, 1.81** | **2.22, 2.80, +37.2 %, 6.01 %** | **108.2 %** | **60.8 %** | 0.76 |
| Blend | 1.69, 1.13 | 2.14, 2.35, +30.6 %, 6.14 % | 91.2 % | 47.6 % | 0.75 |

The effect does not fade with horizon, which fits a slow property of a token, ongoing dilution, better than a selling event near a date. `low_float`, also slow, fits this too. By the rule fixed before opening, the blend goes forward, as `pm_core_b` and `full_stack_b`. On this list the blend is weaker than the 90-day book, and choosing 90 days now would be choosing after seeing. So `pm_core_90` and `full_stack_90` score as well and are marked as chosen after the fact. Forward dates judge both fairly. Neither replaces anything before they have.

## 26. The end of the unlock curve, dilution without the schedule, age, the high, attention and positioning (registered 2026-11-07, before running)

Firm-wide trial count goes to 179. Code: `apex/hl_crowd.py`, `apex/data/crowd.py`. Rules were committed before views or positions were downloaded. DefiLlama's raises and treasury feeds ask for payment, which is left alone.

The first seven are section 18's market-neutral book on Binance's list at seven weekdays, development 2022-03-01 to 2024-12-31 and holdout 2025-01-01 to 2026-09-30, reported capped on this venue's coins too.

- **Cluster 173: `unlock_180`. Cluster 174: `unlock_365`.** Where the unlock curve stops. Each must beat `unlock_blend` on development, 1.44 in section 25, as the blend is the version already going forward. These two read further into today's schedule than any before them, so a schedule revised since would flatter them most.
- **Cluster 175: `dilution_past`.** Minus the growth in unlocked tokens over the last 90 days. Reads no future schedule. Normal bar. **What it decides:** if the longer horizons survive and this fails, hindsight in the schedule becomes the leading explanation for the long end of the curve, and that is written down against them.
- **Cluster 176: `dilution_turn`.** Next 90 days' growth less the last 90 days', as a minus. Short where supply is about to speed up. Must beat `unlock_blend`.
- **Cluster 177: `token_age`.** Log days since the coin's first price in the record, long the oldest. Unlock shorts lean young, 514 days against 640, so this asks whether age is the true cause. Coins older than the record tie and split by a month's volume to the day before. Normal bar.
- **Cluster 178: `near_high`.** Price up to the day before, over its high of the past year, long the nearest. Normal bar.
- **Cluster 179: `wiki_surge`.** Minus the 7-day mean of views of the coin's English Wikipedia page over the 90-day mean, ended the day before. Short the coin everyone has just looked up. The article list is fixed in code, 39 coins, today's pages, so it leans to names that lasted. Two changes were made after the first download and before any view was read against a price: `SAND` was removed, as `The_Sandbox` has views from 2015, years before the token, so that page is about something else; and the download now pauses, as a fast run was refused with 429 on pages that exist. A title that truly has no page stays out. Too few coins and the book stays flat. Normal bar.

- **Cluster 180: `wiki_quiet`.** Long BTC and ETH half each at 1x or flat, while a week's views of Bitcoin's page are under their own 180-day median. Long-side bar, the same spells on random dates, the same dates as above.
- **Cluster 181: `cot_pressure`.** Eleven ETF stand-ins, ETF dates: development 2007 to 2018, holdout 2019 to 2026-09-30. From the CFTC's legacy futures report, speculators' net share of open interest, against its own prior three years, 52 weeks at least. Follows speculators, as hedging pressure says it should. Long the top third, short the bottom, inverse 60-day volatility, gross of one, volatility targeted as the crypto books are. A report dated Tuesday is out on Friday and first used at the Monday close, a little later than it could be. Cost 10 bp a side and 10 %/yr on longs, nothing paid to shorts, which also pay dividends in the ETF's close. At least six markets with a signal or it is flat. The control is random scores on the same report days. If it fails, the opposite is not tried.

Gates, controls and the holdout rule are unchanged. Passing development earns one look at the holdout. Surviving the holdout changes no book: a new sleeve still has to add return to the netted book and go through forward dates.

### Clusters 173 to 181 on development, and what a survivor must do, fixed before any holdout opens

Development on Binance's list, with this venue's coins capped beside it: `unlock_180` 1.70 (2.36), `unlock_365` 1.52 (1.75), `dilution_past` 1.25 (1.90), `token_age` 1.07 (1.98), `near_high` 0.87 (0.12). All five pass their bar. `dilution_turn` -0.52, `wiki_surge` -1.18, `wiki_quiet` -0.38 under random spells' 0.36, and `cot_pressure` -0.80 all fail, and their holdouts stay locked. `cot_pressure` and `wiki_surge` are well above their controls, -1.94 and -1.50, but that is only because a random book pays heavy costs; they lose money, and neither opposite is tried.

**Registered before opening the five holdouts:**

1. A survivor needs a Sharpe over 0.5 and both stresses positive on Binance's list, as before.
2. Then the netted test on this venue's coins, capped at 5 % after netting. `pm_core_b`'s equal-risk carry plus `unlock_blend` is the base. A sleeve is added at the same size. It goes forward as its own paper book only if both Sharpe and return beat the base on **development** dates (2023-06-13 to 2025-06-30) and on holdout dates. Failing either keeps it out of the stack, whatever it scored alone.
3. `dilution_past` has a second job: its result is written down as the measure of how much of the unlock effect does not depend on today's schedule, whether or not it joins.
4. `unlock_180` and `unlock_365` replace nothing. The blend stays the written choice. They read the most of today's schedule, so their holdout reads are the most exposed to hindsight of anything in this document.

### Clusters 173 to 178 opened, and the netted test

Binance's list, seven weekdays:

| Book | Development | Holdout | Total | DD | Late / double | 2025, 2026 | DSR | This venue, capped: dev, holdout |
|---|---|---|---|---|---|---|---|---|
| `unlock_180` | 1.70 | 1.77 | +36.27 % | 8.4 % | 1.69 / 1.64 | 2.07, 1.45 | 0.65 | 2.36, 1.66 |
| `unlock_365` | 1.52 | 1.13 | +21.79 % | 10.4 % | 1.06 / 1.02 | 1.59, 0.60 | 0.33 | 1.75, 0.98 |
| `dilution_past` | 1.25 | 1.26 | +24.39 % | 8.8 % | 1.25 / 1.12 | 1.26, 1.27 | 0.39 | 1.90, 0.71 |
| `near_high` | 0.87 | 0.59 | +10.50 % | 8.4 % | 0.55 / 0.46 | 1.34, -0.26 | 0.12 | 0.12, -0.02 |
| `token_age` | 1.07 | 0.23, **fails** | +3.46 % | 23.1 % | 0.16 / 0.15 | 0.56, -0.15 | 0.05 | 1.98, -0.64 |

The curve is now whole on Binance's list, holdout: 30 days 1.50, 60 days 1.67, 90 days 1.67, 180 days 1.77, 365 days 1.13. It rises to about six months and is falling by a year.

The written netted test, carry plus the blend as base, 2.14 then 2.35, a sleeve added at the same size, capped after netting, this venue's coins:

| Added | Development | Holdout | Result |
|---|---|---|---|
| Base | 2.14, +28.5 %, DD 11.03 % | 2.35, +30.6 %, DD 6.14 % | |
| `unlock_180` | 2.33, +43.3 %, DD 16.30 % | 1.88, +35.0 %, DD 10.31 % | fails, lower holdout Sharpe |
| `unlock_365` | 2.08, +38.6 %, DD 17.08 % | 1.70, +30.2 %, DD 11.67 % | fails |
| `dilution_past` | 2.10, +37.5 %, DD 15.94 % | 1.46, +27.8 %, DD 11.73 % | fails |
| `near_high` | 1.42, +25.7 %, DD 15.33 % | 1.42, +26.1 %, DD 11.57 % | fails |

**None joins the stack.** On holdout dates they correlate 0.72 to 0.89 with the blend, except `near_high` at 0.49, so adding one is mostly a larger bet on the same thing.

**What `dilution_past` decides, as registered.** It reads no future schedule. It correlates 0.85 with the blend on this venue's coins and earns 1.25 then 1.26 on Binance's list, against 1.44 then 1.58 for the blend. So most of the effect on Binance's list does not depend on today's schedule, and hindsight is not the leading explanation for the curve. It is weaker on this venue's holdout, 0.71 against 1.13. Carry plus `dilution_past` in the blend's place gives 2.13, +27.7 %, DD 8.33 %, then 1.83, +25.0 %, DD 8.55 %. That is the fair floor for the netted book if every future schedule read were worthless. It is not a new book.

For information, on seen dates and changing nothing: carry plus `unlock_180` in the blend's place, 2.50 then 2.69, +35.3 %, DD 4.94 %, beside `unlock_90`'s 2.22 then 2.80, +37.2 %, DD 6.01 %. It is not put forward, by rule 4, and the two are the same idea.

Attention and positioning, the two new kinds of data, gave nothing: `wiki_surge`, `wiki_quiet` and `cot_pressure` all lost money on development. Age does not explain the unlock effect, as `token_age` fails its holdout. Lesson: the unlock family is now mapped. Another horizon or cut of it adds a trial and no new return.


## 27. Who is trading, on which side, and at what hour (registered 2026-11-07, before running)

Firm-wide trial count goes to 187. Code: `apex/hl_flow.py`, `apex/data/hourly.py`. Rules were committed and pushed before any bar was downloaded. Everything before this section leaned on price, funding, supply or volume by day. Binance's public archive also gives each perp's trade count, taker buying and hourly closes, for every listed perp. Bars run 2022-01 to 2026-09, so a coin that left the list is still in it. BTC and ETH go back to 2020-01 so that cluster 189 has a year behind it at the start of development.

The first seven are section 18's market-neutral book on Binance's list at seven weekdays, development 2022-03-01 to 2024-12-31 and holdout 2025-01-01 to 2026-09-30, reported capped on this venue's coins too with Binance's flow read onto this venue's names. Each reads only to the day before. Week means seven days, at least five. 90 days means at least 45.

- **Cluster 182: `trade_size`.** Dollars a trade over the week against over 90 days, as a log ratio. Long where the trades are growing, short where small traders are arriving.
- **Cluster 183: `taker_fade`.** Minus the buyers' share of taker dollars over the week less over 90 days. Short the coin being chased. The sign is not independent of what I know: `taker_mom`, following taker flow, made -1.34 on a 15-coin list with a daily book in `docs/MASTER_PLAN.md`. If this fails, the opposite is not tried.
- **Cluster 184: `us_tug`.** 28 days of log return in 13:00 to 21:00 UTC less 28 days of the other hours, at least 21 days. Long the coin US hours are buying, from the idea that overnight and daytime holders differ. Hours are fixed through the year.
- **Cluster 185: `hour_skew`.** Minus 28 days' realised skew of hourly returns, sqrt(N) sum r^3 / (sum r^2)^1.5, at least 21 days. Short the lottery. `hl_lottery` failed on daily highs on this venue, so this asks the question again on finer data and the wider list.
- **Cluster 186: `smooth_mom`.** Over 56 days, at least 42, up hours less down hours as a share of hours. Long the coin rising in many small steps and short the one falling so, as a slow drip of news is said to be underreacted to. Momentum by day has failed here, so this tests only the path.
- **Cluster 187: `us_share`.** The share of a coin's dollars traded in US hours, week less 90 days. Long where it rises.
- **Cluster 188: `leverage_share`.** Minus the perp's share of perp plus spot dollars, week less 90 days. Short where trading is turning to leverage. A coin with no spot pair on Binance has no signal. 1000PEPEUSDT reads spot PEPEUSDT.
- **Cluster 189: `best_hours`.** Long BTC and ETH equally at 1x for six hours a day, on no other market. Each day, the run of six hours, wrapping past midnight, with the best mean return in the year up to the day before. Flat that day if even that run was not positive. A window still open when the next should start means the next is skipped. Late stress opens and closes one hour later. Each side costs 6.5 bp, and funding is paid at each stamp at 00, 08 and 16 UTC at or inside the window. Long-side bar, against the same days in the market at random hours, same dates as above.

Nothing here reads token supply. **What it decides:** a survivor is only worth having if it is a different bet from unlocks. By the rule of section 26, a survivor is added at the same size to carry plus `unlock_blend`, capped 5 % after netting, on this venue's coins, and must beat that base on both Sharpe and return on both development and holdout dates, or it stays out.

Gates, controls and the holdout rule are unchanged. Passing development earns one look at the holdout. Surviving the holdout changes no book, and a new sleeve goes through forward dates.

### A fault in the HYPE hedge, found from a status alert (2026-11-07)

The stack runner reported a hedge gap of +1.71 %. When HYPE rose, the spot grew past its share of equity while the short stayed at its share, and the sale of the extra spot counted the carry sleeve's own HYPE short as part of the hedge, so nothing was sold. The book was left long HYPE by accident, and would have drifted further with each rise. `apex/live/hl_core_exec.py` now takes the sleeve's part out of the short before asking what spot the short still backs. Replayed on a scratch copy of the runner's state at live prices, the gap went from 1.71 % to 0.04 %. The runner then read 0.15 % at its own next cycle and the alert cleared. Paper only, and no backtest here runs through this code, so no result above changes.

### Clusters 182 to 189 on development: all fail, and no holdout opens

Rules went up in commit 310642e before any bar was downloaded. 579 perps downloaded, and the hourly bars rebuild the daily closes and volumes exactly. Binance's list, then this venue's coins capped:

| Cluster | Development Sharpe | Late | Double cost | This venue |
|---|---|---|---|---|
| `trade_size` | -0.28 | -0.18 | -0.81 | -0.90 |
| `taker_fade` | -1.53 | -1.56 | -2.32 | -1.54 |
| `us_tug` | 0.21 | 0.04 | -0.29 | -0.66 |
| `hour_skew` | -0.64 | -0.60 | -0.94 | -0.22 |
| `smooth_mom` | 0.63 | 0.70 | 0.33 | 0.80 |
| `us_share` | -1.07 | -1.30 | -2.02 | -0.32 |
| `leverage_share` | -0.05 | -0.16 | -0.67 | -0.91 |
| `best_hours` | -1.67 | -2.08 | -3.38 | not run |

`best_hours` lost against random hours too, control mean -1.46, so the fees of a daily round trip are the first thing it meets and the best hours of a year did not last. `smooth_mom` is under the 0.75 bar and stays locked, and the bar is not lowered for it. `taker_fade` failed and, as written, the opposite is not tried. Who trades, on which side and at what hour has not shown a sleeve on a weekly book. Random signals made about -2.5 on this list, which is the cost of trading a noisy score, and that led to the next section.

## 28. The netted book, trading less (registered 2026-11-07, before running)

Firm-wide trial count goes to 191. Code: `apex/hl_turnover.py`. No new signal. Measured on dates already seen, with no variant tried: carry plus `unlock_blend`, capped, on this venue's coins, trades 29 times its capital a year on development and 51 on holdout, which costs 3.6 and 5.1 points of return a year before any impact. 41 % of its trades are under 0.05 % of capital and carry 4 % of the dollars. Much of that is the daily change in volatility scale. At $10k many of those trades are under the venue's minimum order of about $10, so the backtest also assumes trades that could not be placed. At $1M, square-root impact takes another 4.6 and 6.2 points.

- **Cluster 190: `net_band`.** A coin's position moves to target only when more than 0.25 % of capital away, and then all the way. A target of zero always trades.
- **Cluster 191: `net_band_wide`.** The same at 0.50 %.
- **Cluster 192: `net_glide`.** Each day a fifth of the way to target, a gap under 0.01 % of capital closed. A coin with no price tomorrow closes in full.
- **Cluster 193: `scale_slow`.** Each sleeve's volatility scale changes only when it has drifted more than 20 % from the value in use. The rest of the book is unchanged.

On this venue's list, dates `HL_DEV` and `HL_HOLD`. The base has been seen on both, so the holdout is new only for the variants. **The bar:** Sharpe over 0.75, late stress and double cost positive, and it must beat the base on both Sharpe and return, both at standard costs and with square-root impact at $1M. All of that on development earns one look at holdout, where it must beat the base in the same four ways. Otherwise the book stays as it is. A survivor goes forward as a paper book beside the base, and changes no running book on this result.

### Clusters 190 to 193 results: two pass, and most of what they add is not yet explained

Rules went up in commit 4485033 before any variant ran. Each holdout was opened once.

| Book | Development Sharpe, return | At $1M | Holdout Sharpe, return, DD | At $1M | Traded a year | Result |
|---|---|---|---|---|---|---|
| base | 2.14, +28.5 % | 1.70, +22.6 % | 2.35, +30.6 %, 6.14 % | 1.87, +24.4 % | 29x, 51x | |
| `net_band` | 2.30, +30.3 % | 1.82, +24.0 % | 2.50, +32.3 %, 6.13 % | 1.99, +25.7 % | 25x, 46x | passes |
| `net_band_wide` | 2.32, +30.5 % | 1.82, +23.8 % | 2.44, +30.7 %, 5.81 % | 1.86, +23.5 % | 22x, 40x | fails holdout at $1M |
| `net_glide` | 1.62, +20.5 % | 1.41, +17.9 % | locked | locked | 18x | fails development |
| `scale_slow` | 2.17, +30.1 % | 1.72, +23.8 % | 2.39, +32.3 %, 5.90 % | 1.90, +25.7 % | 29x, 52x | passes |

**What the pass does not show.** Broken into parts, `net_band` saves only 0.3 to 0.5 points a year in trading cost, gives up 0.1 to 0.3 of funding and gains 1.2 to 1.5 of price return. The cost saving is the part with a reason. The price gain is what most of the pass rests on, I have no mechanism for it, and a 20-day block bootstrap of it has a 5th percentile below zero on both date ranges, -0.15 and -0.30 points. So it cannot be told from chance, and the fair expectation is nearer the cost saving than the headline. Trading a random half of each day's trades, the same cut in turnover with no rule about size, made 1.96 and 2.31 on average, with sd 0.15 and 0.16, so skipping small trades is better than skipping trades at random. That control was run after the holdouts, so it decides nothing.

`scale_slow` holds more, 1.30x against 1.24x on holdout, so part of its added return is added exposure, though its drawdown was also lower. Capacity barely moves, as these rules remove many small trades and few dollars. The widest band shows the limit: past a point the book's lag costs what the trading saved.

**The live runner already trades this way.** `apex/live/hl_core_exec.py` has a no-trade band of 0.30 % of equity, closes in full and has a $10 minimum, where the band tested here is 0.25 % and backtests of the base have none. So this result removes a small understatement of what the runner would do, rather than offering a new gain to switch on, and no runner changes. `pm_core_band` and `pm_core_slow` go forward as paper books beside `pm_core_b`.


## 29. Sources this system had never read (registered 2026-11-07, before running)

Firm-wide trial count goes to 201. Code: `apex/hl_wide.py`, `apex/data/wide.py`. Rules were committed and pushed before any of this was downloaded. Only field names and date ranges were looked at first. Coinbase, Kraken, Bitfinex, Bybit, Bithumb and MEXC fail certificate checks from this machine, and that is left alone.

Cross-section books are section 18's market-neutral book on Binance's list at seven weekdays, development 2022-03-01 to 2024-12-31 and holdout 2025-01-01 to 2026-09-30, reported capped on this venue's coins too. Fewer than 15 coins with a signal and the book is flat. Timing books hold BTC and ETH half each at 1x or flat, long-side bar, against the same spells on random dates.

**Korea.** Upbit's won market lists only what trades there today, so a coin Upbit has dropped is missing, which is a bias to keep in mind.
- **Cluster 194: `kimchi_rel`.** A coin's price against Bitcoin in Korea, over the same on Binance, less one, so that Bitcoin's own premium and the won cancel out. Minus a week's mean to the day before: short what Korea has overpaid for. A gap past 50 % is taken as a different token with one ticker, and is blank.
- **Cluster 195: `korea_surge`.** Minus the log of Upbit's dollars over Binance's perp dollars, week against 90 days. Short where Korean retail has just arrived.
- **Cluster 196: `kimchi_market`.** Timing. Long while a week's mean premium of Bitcoin in Korea, in dollars at Yahoo's exchange rate, read to the day before, is under its own 180-day median.
- **Cluster 197: `upbit_listing`.** Short at the close of a coin's first day on Upbit's won market, if it had a month on Binance and was among the list's 200 most liquid, for 14 days, at fixed risk per position with a BTC hedge, as in `funding_spike`. At least 20 events on development. The control is the same number of shorts on the same days on other coins. This enters after the announcement's first jump, so it asks only whether the jump fades.

**Chains.** Coin Metrics' free community data, two days old.
- **Cluster 198: `mvrv_low`.** Minus log market value over realised value, against its own past year, at least 180 days. Long the coin whose holders are underwater by its own standard.
- **Cluster 199: `active_growth`.** Log of 28 days' active addresses over 180 days', at least 90. Long the growing network.

**Money.**
- **Cluster 200: `tff_managers`.** Timing. Long while asset managers' net share of open interest in CME Bitcoin futures is above its own past year, at least 26 weeks. A report dated Tuesday is first used at the Monday close. A report over 21 days old is no signal.
- **Cluster 201: `net_liquidity`.** Timing. Long while the Treasury's cash plus the Fed's reverse repo fell over 28 days, two days old.
- **Cluster 202: `etf_flow`.** Timing. Long while the last five reported days of spot Bitcoin ETF flows sum above zero, two days old. These funds began in January 2024, so its dates are its own: development 2024-02-01 to 2025-06-30, holdout 2025-07-01 to 2026-09-30.
- **Cluster 203: `basis_low`.** Timing. Long while the mean annual basis of BTC and ETH on Binance's nearest dated future with 14 days or more to run, read to the day before, is under its own 180-day median. The premium is the price of being crowded.

Gates, controls and the holdout rule are unchanged. If a test fails, the opposite is not tried. A survivor must then, as in section 26, be added at the same size to carry plus `unlock_blend`, capped 5 % after netting, on this venue's coins, and beat that base on Sharpe and return on both date ranges, or it stays out.


### Clusters 194 to 203 results: one survives alone, and none joins the stack

The first download stopped on a wrong parameter name for Coin Metrics, which was corrected with no data read. 300 Upbit markets, 133 Coin Metrics files. Treasury, reverse repo and premium values matched known history before any was compared with a price.

| Cluster | Development Sharpe | Bar | Result |
|---|---|---|---|
| `kimchi_rel` | 0.50, late 0.31, double cost -0.15 | 0.75 | fails, this venue 0.25 |
| `korea_surge` | -0.69 | 0.75 | fails |
| `kimchi_market` | 0.02, random spells 0.41 | control + 2 sd | fails |
| `upbit_listing` | 1.00, late 0.39, double cost 0.91, control 0.00 | 0.75, 20 events | passes on 26 events |
| `mvrv_low` | -0.34 | 0.75 | fails |
| `active_growth` | 0.74, late 0.77, double cost 0.54, this venue -0.89 | 0.75 | fails by 0.01, and stays locked |
| `tff_managers` | 0.00, random spells 0.45 | control + 2 sd | fails |
| `net_liquidity` | 0.50, random spells 0.20 sd 0.43 | control + 2 sd | fails |
| `etf_flow` | 1.30, random spells 0.42 sd 0.74 | 1.90 | fails on its own short dates |
| `basis_low` | 0.07, random spells 0.49 | control + 2 sd | fails |

**`upbit_listing` holdout, opened once:** Sharpe 1.09, +1.70 % a year on 1.57 % volatility, DD 1.39 %, late 0.83, double cost 0.96, 2025 1.10, 2026 1.06, DSR 0.29. It survives on Binance's list. Coin by coin, the median listing day jumped 13.3 % then 7.1 %, and over the next 14 days the median coin lagged BTC by 6.4 % on development and 10.9 % on holdout, with 69 % and 82 % behind BTC. The mean was -2.9 %, t -0.6, then -8.2 %, t -2.4, and the worst event went 81 % against a short. Upbit lists only what it still trades, so a delisted coin is missing, and those would probably have helped a short. Entry is after the jump, as the announcement itself is not in this data.

**The written test fails.** On this venue's coins there are 21 and 24 events, and alone it makes 1.13 then 0.13. Added at the same size to carry plus `unlock_blend`: 2.03, +28.3 %, then 2.32, +33.3 %, against 2.14, +28.5 %, then 2.35, +30.6 %. It lowers Sharpe on both, so it stays out, even though its correlation with the book is only 0.10 to 0.12. It is the first source in many rounds that is a different bet, and its pattern is real enough on Binance's list to name, but this venue does not have enough of the events.

### An audit of the netted book's blind side (2026-11-07, no trial, nothing chosen)

Questions the search had never asked of the book it depends on, carry plus `unlock_blend` on this venue's coins.

**The signal is a day older live.** The backtest reads Binance's funding at the day's close. The live book reads the rebuilt premium file, published about a day later, and shifts it a day. Read as the live book reads it: 2.06, +27.1 %, then 2.33, +30.4 %, against 2.14 and 2.35. A small flattery, now measured.

**What it is betting on.** Against BTC, alts over BTC, small over large, momentum and high volatility over low: alpha +17.9 % a year, t 1.9, on development, and +32.8 %, t 3.0, on holdout, with R squared 0.23 and 0.13. So most of the return is not these factors. It does lean: BTC +0.09 and +0.05, short high volatility -0.11 and -0.07, all significant. Net exposure averages +0.08 and reached +0.32. Most of the price return is on the long leg, +20.3 % and +17.5 % a year, against +4.0 % and +9.3 % on the short leg. BTC's worst tenth of days cost -0.21 % a day on development and -0.02 % on holdout.

**How much evidence there is.** With 201 trials counted the DSR is 0.79 on development and 0.83 on holdout, under the 0.90 gate, where one trial would read 0.997 and 0.996. The standard error of a Sharpe over the 457 holdout days is about 0.9. Without its best 10 days the holdout's return falls from +30.6 % to +13.2 % a year. The second half of 2023 made -1.22. Holdout quarters run from 1.05 to 3.71. Funding gave +0.8 % a year on development and +8.9 % on holdout, so the two periods did not earn in the same way. 34 names have opened a holdout, and every later comparison on those dates has seen them, so only forward dates are clean.

**The wick.** Daily closes hide the day. Taking every coin at its own extreme of the day at once gives -50.2 % on 2025-10-10, a day that closed +1.4 %, and that reading is wrong in the alarming direction, as shorts' highs came hours before longs' lows. Replayed on one clock with Binance's one-minute bars and each coin stretched to this venue's own low or high: -9.45 % at 21:18 UTC using every coin's adverse extreme inside the minute, and -1.14 % at minute closes, because the shorts fell further than the longs. The other worst days at minute closes: 2024-03-05 -5.20 %, 2026-08-22 -1.29 %, 2024-02-28 -0.80 %. Maintenance margin in the stack, HYPE spot at 0.65 loan value, its 1x short and the book's worst, never fell under 3.3 times on the days with HYPE bars. The hourly 8 % stop would not have tripped on these days at minute closes. The 3 % stop of the smaller runner trips on 2024-03-05 at any minute of the hour, on a day that ended -3.93 %. **What this does not cover:** Binance's minutes are not this venue's, whose book may have gapped further, fills on that night would have been far from any of these prices, and auto-deleveraging of the book's winners is not modelled at all. Only the worst days by the first reading were replayed.

**The cost.** The book assumes 5.2 bp of slippage a side, weighted by what it trades. The tape's depth gives 1.45 bp for $1k a trade, 3.31 bp for $10k and 8.41 bp for $100k, on 46 coins carrying 47 % of 2026's traded dollars. So the assumption is fair to generous up to about $10k a trade and short by $100k. The tape is 2.4 quiet days, not a night like the one above.

## 30. What the venue warns about (registered 2026-11-07, before running)

Firm-wide trial count goes to 202. Code: `apex/hl_notice.py`, `apex/data/notices.py`. Rules were committed and pushed before any return on these events was read. Binance's public announcement catalog gives each notice's exact release time.

Where the idea came from: `apex/idea_mill.py`, where abliteration.ai's model proposes hypotheses from a brief holding no results. It adds no trial, and only what is registered here counts. About 90 of its ideas were read. This rule was written by hand from its delisting ideas, whose details did not survive checking: it assumed 30 days of warning, and futures delisting notices I sampled give 2 to 3 days, so those are left out as too short to trade.

- **Cluster 204: `warned_short`.** Short the perp at the close of the UTC day Binance releases a monitoring tag on the coin (a title extending the tag to it) or a spot delisting notice for it (a title of the form "Binance Will Delist X on date"), for 14 days, at fixed risk per position with a BTC hedge, as in `funding_spike`. The coin must have a 30-day median of at least $2M a day to the day before, and 60 days of prices. Must have at least 20 events on development. The control is the same number of shorts on the same days on other coins over the same floor. Development and holdout dates are `apex/hl_multi.py`'s, 2022-03-01 to 2024-12-31 and 2025-01-01 to 2026-09-30.

**What was seen first.** Event counts by date range and liquidity, and volume at notice, with no return read. Tags and delistings apart at a top-200 list gave 8 and 9 events on development, under the bar. The merging and the floor were fixed from those counts, and give 24 events on development and 57 on holdout dates, over 60 coins. Holdout dates have been seen by earlier strategies, not by this rule.

**Costs.** Base cost is twice `_net`'s, as its slippage is flat outside the top 50 and flatters coins this thin. The double-cost test is therefore four times.

**Weak points known now.** Tags begin in October 2023, so development is thin and late. A coin's release time is the catalog's, which could have been edited later. Tagged coins may simply be small falling coins, which the control on the same floor only partly removes. A perp can be delisted while held, and the book holds nothing into a day with no price, so the exit is at the last price and that may flatter it.

Gates, controls and the holdout rule are unchanged. If it fails, the opposite is not tried, and neither is another floor or hold. A survivor must then, as in section 26, be added at the same size to carry plus `unlock_blend`, capped 5 % after netting, on this venue's coins, and beat that base on Sharpe and return on both date ranges, or it stays out.

### Cluster 204 result: `warned_short` fails development, and its holdout stays locked

| Book | Development Sharpe | Return a year, vol, DD | One day late | Double cost | Control mean, sd, best | DSR | Result |
|---|---|---|---|---|---|---|---|
| `warned_short` | 0.82 (2023 0.81, 2024 0.99) | +1.4 %, 1.7 %, 2.7 % | 0.35 | 0.67 | 0.51, 0.47, 1.36 | 0.20 | fails: control mean above zero |

It clears the 0.75 bar, the late test and the double-cost test, and fails on the control. Shorting random coins over the same floor on the same days, hedged, earned 0.51 on average, and 0.82 is less than one standard deviation above that, so the notices cannot be told from being short thin coins at those dates. Being a day late cuts it by more than half, which also suggests that what is specific to the notice goes quickly. The book is flat most days and small, at 1.7 % vol.

No other floor, hold or split into tags and delistings is tried, and the opposite is not tried. The notice data stays in `apex/data/notices.py`. The idea mill's first test therefore adds nothing to the book, and its other ideas stay unregistered.


## 31. What the resting order book says (registered 2026-11-07, before running)

Firm-wide trial count goes to 204. Code: `apex/hl_depth.py`, `apex/data/depth.py`. Rules were committed and pushed before any of these files was downloaded, except for one recent file each of BTC and APT, read for field names. No signal or return has been computed.

Binance's archive holds `bookDepth` for its perps from 2023-01-01: dollars resting within 0.2, 1, 2, 3, 4 and 5 % of the price on each side, about every 30 seconds. No test here has read it. The sources audit that found it also found the archive's option summaries stop in October 2023 after about five months, so options are out, and that its liquidation and best-quote files stop in 2024.

Each coin-day is the median through the day at each level. A file is half a megabyte, so every fifth day is read, which also moves through the weekdays. A sample stands for up to 10 days, then the signal is blank, and a file is used the day after its own day. Books are the market-neutral book of section 18 at seven weekdays, on the 100 most liquid, volatility target as usual, with random signals as the control. Files are read for coins on that list or joining it within 80 days, delisted coins included. Development is 2023-04-01 to 2024-12-31, as the signal needs 75 days of files, and holdout is 2025-01-01 to 2026-09-30.

- **Cluster 205: `mm_exit`.** Dollars within 1 % on both sides over the 15-day median of dollars traded, so that price and activity cancel. Log of its mean over the last 3 samples, less its mean over the 12 before those, with at least 8. Long where it rose, short where it fell. Market makers must quote, and when they pull back it shows here before it shows in the price.
- **Cluster 206: `depth_skew`.** Bids less offers over their sum within 5 %, mean of the last 3 samples. Long where more waits to buy than to sell.

**Weak points known now.** Resting orders can be pulled and may be placed to be seen, and some are far from the price. The first signal may restate low volatility or reversal, since depth tends to follow a calm, so its correlation with those is reported and a survivor explained by them does not count as new. Base cost is `_net`'s.

Gates, controls and the holdout rule are unchanged. If a test fails, the opposite is not tried, and neither is another level or window. A survivor must then, as in section 26, be added at the same size to carry plus `unlock_blend`, capped 5 % after netting, on this venue's coins, and beat that base on Sharpe and return on both date ranges, or it stays out. A live version would need the depth from this venue's own recorder, which has only a short history.


## 32. When the venue forces leverage down (registered 2026-11-07, before running)

Firm-wide trial count goes to 205. Code: `apex/hl_notice.py`, `apex/data/notices.py`. Rules were committed and pushed before any return on these events was read.

Binance's notices on leverage and margin tiers carry tables of each contract's old and new tiers, and say that existing positions opened before the update will be affected. So someone is bound by a written rule to cut size, which sets this apart from `warned_short`, where the notice only warns. Of 187 such notices, delisting notices left out, 11 gave no table. They hold 820 contract changes: 286 cuts in maximum leverage, 168 raises and 366 with no change.

- **Cluster 207: `leverage_cut`.** Short the perp at the close of the UTC day a notice lowering its maximum leverage is released, for 14 days, at fixed risk per position with a BTC hedge, as in `funding_spike`. Every other setting is `warned_short`'s, fixed before this was looked at: a 30-day median of at least $2M a day to the day before, 60 days of prices, at least 20 events on development, twice `_net`'s base cost, and a control of the same number of shorts on the same days on other coins over the floor. Dates are `apex/hl_multi.py`'s.

**What was seen first.** Event counts by date range and liquidity, with no return read: 55 events on development and 159 on holdout dates, over 149 coins and on 99 days. Counts for cuts of half or more were also read, 25 and 109. That narrower form is not tested.

**Weak points known now.** Notices batch many coins, so 214 events fall on 99 days and are less independent than they look. Change times are often hours after release, so at the day's close the forced selling may be over, which the one-day-late test will partly show. The venue may cut leverage on coins that have just moved, so this can restate reversal or momentum. Cuts rose sharply in 2025, so development is sparser than holdout. `warned_short` failed on a control that also earned, and this may too.

Gates, controls and the holdout rule are unchanged. If it fails, the opposite is not tried, raises are not tried as a long, and neither is another floor, hold or cut size. A survivor must then, as in section 26, be added at the same size to carry plus `unlock_blend`, capped 5 % after netting, on this venue's coins, and beat that base on Sharpe and return on both date ranges, or it stays out.


### Cluster 207 result: `leverage_cut` fails development, and its holdout stays locked

| Book | Development Sharpe | Return a year, vol, DD | One day late | Double cost | Control mean, sd, best | DSR | Result |
|---|---|---|---|---|---|---|---|
| `leverage_cut` | 1.16 (2022 3.72, 2023 0.12, 2024 1.27) | +2.5 %, 2.1 %, 2.4 % | 0.96 | 1.00 | 0.63, 0.29, 1.36 | 0.30 | fails: control mean above zero |

It clears every test but the control, whose mean must be at or below zero. It is 1.8 sd above that control's mean and under its best run. Most of its strength by year is late 2022, on few events, and 2023 is about zero. It holds up a day late, unlike `warned_short`, so what it has is not a quick reaction to the notice.

**The same failure twice.** Random shorts on other coins over the same floor earned 0.51 on `warned_short`'s days and 0.63 on these, hedged with BTC and at twice the base cost. So on these dates a hedged short on a thin coin was paid whichever coin was picked, and an event rule must beat that. It says nothing yet about whether such a short pays in general, because these controls hold only on event days and were seen after the fact. The rules are not changed for it: raises are not tried as a long, nor another floor, hold or cut size.


## 33. What a dated future pays by being dated (registered 2026-11-07, before running)

Firm-wide trial count goes to 206. Code: `apex/hl_term.py`. Rules were committed and pushed before any return of this trade was computed. The contract prices are those cluster 203's session downloaded, and I have read only their field names, dates and file count.

A dated future must meet its underlying at expiry, so the premium is largely known at entry. Being long a perp costs funding instead. `basis_low` uses the premium to time the market. This holds the spread.

- **Cluster 208: `term_carry`.** For BTC and ETH, half each. Each day's contract is the nearest with at least 7 days to run. Short it and long the perp when its premium over the perp, as a year's worth on the days left, beats the mean of the last 30 days' funding, also as a year's worth, by at least 2 %. At least 20 days of funding. Flat otherwise, and never the reverse. Decided at the close and held through the next day. Each leg costs the taker fee plus 2 bp, and a roll pays the future's leg both ways. Funding is charged on the perp. The control holds each contract the whole time it is chosen on a random side. Dates are `apex/hl_multi.py`'s.

**What this figure is.** A return on notional and not on capital, with no volatility target. The Sharpe of a spread like this flatters it, as most days are small and the bad day is not in the data. Margin is not charged, and past work here shows that can undo a hedged book, so a survivor must have its margin measured before anything else. It holds at most about 10 contracts a year on two coins, so few independent bets.

**Can it be traded from here?** Binance's futures API does not connect from this machine, and Binance has security incident notices dated from 2026-10-30, so a survivor is scored on paper only. It has no form on Hyperliquid, which lists no dated futures.

Gates and the holdout rule are unchanged. If it fails, the opposite is not tried, and neither is another threshold, roll day or coin. A survivor must then, as in section 26, be added at the same size to carry plus `unlock_blend` and beat that base on Sharpe and return on both date ranges, or it stays out.


### Cluster 208 result: `term_carry` fails development, and its holdout stays locked

| Book | Development Sharpe | Return a year on notional, vol, DD | One day late | Double cost | Control mean, sd, best | DSR | Result |
|---|---|---|---|---|---|---|---|
| `term_carry` | -3.75 (2022 -4.26, 2023 -4.12, 2024 -4.18) | -3.1 %, 0.8 %, 8.5 % | -3.74 | -5.45 | -0.62, 0.64, 0.79 | 0.00 | fails |

Looked into after the result, on development only, as a figure that extreme could have been a fault. It is not one. Contracts meet the perp at the end as they should. Before cost it makes -0.24 % a year, Sharpe -0.30, and cost takes the rest over 255 trades, as the rule goes in and out 28 times per coin. That churn is a flaw of the rule, but fixing it would not help, since the spread held all the time also loses, -2.75 % and -2.81 % a year net.

**Why.** The median premium is 6.3 % on BTC and 5.5 % on ETH, a year's worth, against 6.5 % of funding on each. The market prices the two as one thing, so there is no gap to hold. No variant is tried.


### Clusters 205 and 206 results: the resting order book adds nothing, and both holdouts stay locked

555 coins and 40,777 sampled days were read, 2023-01-01 to 2026-09-27, with no failed file. Both rules ran as registered. The trial count is unchanged, as section 31 already counted them.

| Book | Development Sharpe | Return a year, vol, DD | One day late | Double cost | Control mean, sd, best | DSR | Result |
|---|---|---|---|---|---|---|---|
| `mm_exit` | -0.35 (2023 -1.42, 2024 0.47) | -4.2 %, 10.6 %, 14.4 % | -0.25 | -0.67 | -2.80, 0.62, -1.74 | 0.01 | fails |
| `depth_skew` | -2.20 (2023 -1.28, 2024 -2.91) | -22.1 %, 11.1 %, 36.4 % | -2.03 | -2.56 | -2.86, 0.71, -1.51 | 0.00 | fails |

Looked into after the result, on development only, before any volatility target.

- **`mm_exit` beating its control by about 4 sd is not a signal.** Before cost it makes Sharpe -0.13. The control loses more because random signals turn over 0.047 of the book a day against this rule's 0.020, and five random seeds before cost made -0.22 to 1.18.
- **The overlap the registration asked for.** `mm_exit` has a daily return correlation of 0.56 with a plain 20-day low volatility book on the same coins, and 0.03 with 5-day reversal. So what little it holds is largely low volatility, as feared. That low volatility book made 0.68 here, which is not a finding, as it was only a diagnostic.
- **`depth_skew` loses before cost as well, Sharpe -1.86.** Coins with more resting to buy did worse. That invites the opposite trade, and it is **not tried**. Section 31 ruled it out before the run, and a sign chosen after seeing the result would be no evidence. It was not one of the rules this count paid for.

No variant of level, window or sampling is tried.


## 34. How much of the market is one trade (registered 2026-11-07, before running)

Firm-wide trial count goes to 207. Code: `apex/hl_absorb.py`. Rules were committed and pushed before any return or any value of this measure was computed.

No test here has asked how much coins move together, as opposed to which coin moves. `pca_statarb` (cluster 76) traded the leftovers after removing the common move, and it did not time anything on the size of that common move. The idea comes from work on stock markets, where a high share of variance in one factor is read as a market with little room left: everyone holds the same trade, so a shock has few buyers.

- **Cluster 209: `absorb_low`.** Timing, long only. Each day, take the coins on `eligible`'s list of the 50 most liquid with all 30 of the last daily log returns, at least 20 coins. The share is the largest eigenvalue of their correlations over the number of coins. In the market when today's share is below the median of the 365 days before today, with at least 180. Long BTC and ETH, half each, 1x, decided at the close and held through the next day. Flat otherwise. Long-side bar with the sleeve's spells on random dates, as for `wiki_quiet`. Dates are `apex/hl_multi.py`'s.

**Why it may fail, stated now.** Timing BTC and ETH has a poor record here: `basis_low`, `tff_managers` and `stable_flow` all failed their controls. Coins tend to move together in falls, so the share may only restate recent price, and it is reported against a 30-day trend rule on the same coins. A survivor explained by that does not count as new. Sampling error in 50 correlations from 30 days is large, so the share is noisy. Few independent spells fit in under three years of development. It carries market risk, unlike the rest of the book.

Gates and the holdout rule are unchanged. If it fails, the opposite is not tried, and neither is another window, coin list, threshold or asset, nor the share used to size another book. A survivor must then, as in section 26, be added at the same size to carry plus `unlock_blend` and beat that base on Sharpe and return on both date ranges, or it stays out.


### Cluster 209 result: `absorb_low` fails development, and its holdout stays locked

| Book | Development Sharpe | Return a year, vol, DD | One day late | Double cost | Control mean, sd, best | DSR | Result |
|---|---|---|---|---|---|---|---|
| `absorb_low` | 0.81 (2022 -1.10, 2023 1.47, 2024 1.06) | 26.7 %, 38.6 %, 33.2 % | 1.23 | 0.79 | 0.36, 0.38, 1.04 | 0.15 | fails: under control + 2 sd, 1.12 |

Against a plain rule, long the same coins when their mean 30-day return is above zero, as the registration asked: that rule makes 0.78 on development, about the same as this. The two agree on 60 % of days and their returns correlate 0.70. Those were only diagnostics, and the rule is not a candidate.

The late figure of 1.23 is above the on-time 0.81. With 14 spells, that swing is what few independent spells look like, and it is not taken as a sign the rule is better a day late. No variant is tried.

### Sources read and not registered, 2026-11-07

Snapshot governance votes, with no trial used. A hand-written map of DAOs to listed coins gave 34 coins and 11,595 closed proposals. A title search for votes that change supply found 171, a sample of which was largely noise such as lending supply caps and joke votes, with about 16 in the holdout years before any cleaning. That is too few, on counts alone, with no price read.


## 35. Absorption at the volume profile, as order-flow traders teach it (registered 2026-11-08, before running)

Firm-wide trial count goes to 208. Code: `apex/vp_delta.py`. Rules were committed and pushed before any trade was simulated. Asked for by the owner from a video on volume profile and delta. Before fixing the threshold I read only the spread of the 5-minute delta ratio on development minutes, with no price after it.

The teaching: the price where most traded over the last day is where the market agreed on value. When price comes back to it and sellers hit it hard but it holds, buyers are soaking up the selling, so the bounce is the trade. Section 5c-ter of `docs/MASTER_PLAN.md` already gave a model the point of control and cumulative delta divergence among 33 features, with nothing found. That tested them as loose inputs. This tests the one rule as taught.

- **Cluster 210: `vp_absorption`.** The 10 coins of `data/m1`, Binance perps, 1-minute bars with taker buying. Each hour's point of control is the 60-bin price, by close, with the most dollars over the 1,440 minutes before that hour began. Delta over 5 minutes is taker buying less taker selling over all taker dollars. **Long** at the close of a minute when the close 5 minutes earlier was above the level, this minute's low reached it, it closed back above, and delta is -0.30 or lower. The 5 minutes must sit inside one hour, so that one level applies to them all. **Short** is the mirror, at +0.30 or higher. Entry at the next minute's open. Stop 2 bp beyond the 5-minute window's extreme, at least 10 bp away, target 2R, out at the close after 240 minutes. A minute touching both is the stop. One position a coin at a time, one entry a coin an hour. 0.5 % of capital at risk a trade, notional capped at capital. Cost 13 bp a round trip, as in the earlier minute tests.
- **Gates.** Development 2024-01-02 to 2025-12-31, daily return on capital, all coins together. Sharpe over 0.75, positive entering a minute late and at double cost, at least 100 trades, and above the mean plus 2 sd of 20 controls that take the same moments with a coin-flip side. A pass opens the 2026-01-01 to 2026-09-30 minutes once. They have never been used, and this spends them.
- **Reported, never a gate.** The same at 3 bp, near a cheap venue's round trip, and before cost. Hyperliquid's builder markets are that cheap, but they have no history with taker buying, so a result that lives only at 3 bp cannot be checked or traded from here yet.

**Why it may fail, stated now.** Every minute test here met the cost wall: about 2 bp of follow-through against 13 bp of cost. The confluence model found no edge in these same inputs. The level comes from closes, not a tick profile, and Binance's taker flow is not this venue's. If it fails, no other threshold, profile length, bin count, target, stop or coin list is tried, and neither is the opposite.


### Cluster 210 result: `vp_absorption` fails development, and the 2026 minutes stay locked

| Development, 2024-01-02 to 2025-12-31 | Figure |
|---|---|
| Trades | 12,030, 16.5 a day, 56 % long |
| Sharpe at 13 bp | -29.82 (2024 -28.37, 2025 -31.38), every coin between -8.9 and -15.0 |
| Net a trade | -12.56 bp of capital, summing to -755 % a year before compounding, which is ruin |
| One minute late, double cost | -28.37, -37.43 |
| Random sides at the same moments, 13 bp | mean -24.06, sd 0.77, best -22.20. The rule is under even them |
| At 3 bp, information only | -8.70 |
| Before cost | 1.43, mean +0.031 R, win rate 34.4 % at 2R |

Looked into after the result, development only. **Before cost the rule is no better than a coin flip at the same moments:** random sides made 1.47, sd 0.56, mean +0.029 R. So the absorption signal says nothing about direction. What little there is before cost belongs to the moments and the stop shape, not the side. The stop sits at the 10 bp floor at the median, so 13 bp of cost is 1.3 R a trade. Cheap fees would not save it, as 3 bp still gives -8.70.

This is the same answer as 5c-ter in `docs/MASTER_PLAN.md`, now for the rule as taught rather than as model inputs. No variant is tried.


## 36. An outside review, and what was taken from it (2026-11-08, no trial, nothing chosen)

An outside reviewer, Nino (`ZenYoda3`), read the branch at `2064891` with a second AI family and sent a report and eight commits. The reports are kept in `docs/outside-review/`. Each claim about this code was checked here before anything was taken.

**What it found, and what was done.**

| Finding | Checked | Done |
|---|---|---|
| The stacked books were chosen on months already seen, and their returns cannot be underwritten. Its planning range: 3 to 8 % a year for `hl_core` and 5 to 25 % for a stack, with zero or a loss possible | True, and said here before | Planning figures in this log are to be read against that range, not the backtests |
| Daily `*_daily.parquet` files are rebuilt from history at each scoring, so a forward day can rest on a position no one held | True | Its forward ledger was taken: `apex/fund/ledger.py`, hourly in both `hl_tick` and the PC's `fund_tick`, for `hl_core` and `full_stack_b`. Each line fixes the units held before they earn, is chained to the one before, and is time-stamped by DigiCert, Sectigo and four OpenTimestamps calendars. `python apex/fund/ledger_verify.py state/ledger` checks it with the standard library and openssl. First line 2026-11-08 03:16 UTC, hash `5db6cda43b2651db432eef883bd083a859bcbaa556d3dfc03aeedb4bc5b92c96`, PASS |
| ccxt sends a market order as an IOC limit 5 % away unless given `slippage` | True | Both testnet order paths now pass 0.5 % |
| `P.shift(-1).notna()` closes a position the day before a missing price, which reads the future | True as code. Measured below | Left as it is |
| Costs are charged on weight changes, not on the unit trades that keep weights constant | True | Not changed. Its own estimate is about half a point a year on `hl_core` |
| The DSR uses a fixed trial variance from the early six-cluster book | True: `apex/factors.py:119` | Not changed. Its estimate puts `hl_core` at about 0.894 against the 0.90 gate, so read DSR here as a fragile label |
| 98 of 120 `xyz` markets are isolated margin only, and nothing reads `marginMode` | True that nothing reads it | Open. The fade's margin and idle-cash figures assume cross margin |
| Under portfolio margin idle USDC earns about 3.2 % | Not checked here | Open. No backtest counts it |
| Indonesia's PMK 50/2025 may charge 1 % of transaction value through foreign platforms | The rate exists: a final income tax on **sales of crypto assets**, 0.21 % on licensed local platforms and 1 % on foreign ones (pajak.go.id, DDTC, KPMG). No source found puts cash-settled perps in it, and the owner says it does not apply to them | Working assumption: 1 % on the HYPE spot leg's sales only, which trade a few times a year, so small. The review's case of 1 % on all perp notional is not supported by the text found. Worth one question to an adviser on perps |

**The missing-price mask, measured.** Binance's list, 961 coin-days where a price is followed by none. The same books with each coin's last price carried one day into a gap, so a position is held into it instead of closed the day before:

| Book | As built: development, holdout | Held into gaps | Net effect over all dates |
|---|---|---|---|
| Carry, staggered | 0.847, 0.582 | 0.844, 0.582 | -0.10 % |
| `unlock_blend`, staggered | 1.443, 1.579 | 1.443, 1.579 | -0.03 % |

A position's return on a day with no price is zero either way, so the mask cannot dodge a move. It only brings the exit cost a day forward, and holding instead costs slightly more. What neither version shows is the price a delisted perp actually settles at, which this data does not hold.

**Two faults found while installing it.** The PC's task runs `fund_tick`, not `hl_tick`, so the ledger had only been wired for a server. And a machine-wide `OPENSSL_CONF` naming a missing file, left by PostgreSQL's ODBC driver, stopped openssl before any check, while Python names no root file on Windows. The verifier now drops a dangling `OPENSSL_CONF` for its own call and offers certifi's roots when installed.


## 37. The fade on isolated margin, measured (2026-11-08, no trial, nothing chosen)

The outside review found that most builder markets take isolated margin only and that nothing here read it. Read from the venue on 2026-11-08: of `xyz`'s 143 markets, 23 are delisted, 114 are `noCross` and 7 `strictIsolated`, and 22 take cross margin. Portfolio margin nets cross positions only, so an isolated leg needs its own cash, which the book's HYPE cannot back.

**On the fade's own 43 weekends:** 59 % of its gross sat on isolated-only markets, at the median and the mean, and never under 20 %. Isolated markets held top out at 10x, five at 20x. At 10x a leg is liquidated after about a 5 % move against it, as maintenance is half of initial. On 4-hour closes from entry to exit, 16 of 436 isolated legs moved more than 5 % against the book, 6 more than 8.3 %, and 2 more than 16.7 % (ZHIPU 21.5 % on 2026-07-19, MINIMAX 17.1 % on 2026-07-26). Moves inside a bar can only add to these.

**What the runner now does.** `apex/live/stack_exec.py` reads each market's margin mode, top leverage and delisting from the venue once a day, `state/hl_core_exec/margin_modes.json`. Isolated legs are counted at 3x, so a leg survives about a 17 % move, and their cash counts in full against what the HYPE can back, as it has to be borrowed against it. A builder market the venue has not described counts as isolated. `last_run.json` gives isolated cash and any leg on a delisted market, and `hl_status` reports both for all three stack runners and alerts on either.

**What it shows, with last weekend's fade legs on today's targets:**

| Runner | Margin use, old rule | Counted by margin mode | Isolated cash |
|---|---|---|---|
| `stack` | 0.71 | 0.87 | 25 % of equity |
| `stack_c` | 0.75 | 0.90 | 25 % |
| `stack_n` | 0.86 | **1.01** | 25 % |

**`stack_n`, the netted book, does not fit on a fade weekend as built**, and the other two leave little room. No rule changes on this. Before real money, the fade's size in a stack has to be set so the weekend fits, and whether borrowed USDC can fund isolated margin under portfolio margin needs an account to see. The backtests' returns do not include the cost of borrowing that cash, about 5 % a year on a quarter of equity for two days a week, roughly 0.2 points a year.

Also fixed: `hl_hold.fade_weights` read a column named `share` where the legs name it `w`, so it always returned nothing. Nothing called it, so no result changes.


## 38. Three accounting checks from the outside review (2026-11-08, no trial, nothing chosen)

**1. The luck correction used too narrow a spread.** The DSR here assumed that Sharpe varies across trials as it did in the early six-cluster ETF book, an annual spread of 0.45. This search's own 113 recorded results, the first figure in each results row that names a book, spread 1.38 plain and 0.91 from the interquartile range, with a median of 0.70. Rows are not all independent trials, so this is an estimate, but either figure is two to three times the old one. Backtests on Binance's list, 2022-03 to 2026-09, at 208 trials:

| Book | Sharpe | DSR at 0.45 | at 0.91 | at 1.38 |
|---|---|---|---|---|
| Carry, staggered | 0.75 | 0.14 | 0.00 | 0.00 |
| `unlock_blend`, staggered | 1.49 | 0.70 | 0.01 | 0.00 |
| Both, netted | 1.52 | 0.71 | 0.02 | 0.00 |
| `weekend_fade`, 43 weekends | 2.67 | 0.96 | 0.57 | 0.07 |

So no book here clears the 0.90 DSR gate once the search's own spread is used, and the gate passes recorded earlier read high. That changes no running book, and it is what this log already says in words: only forward dates are clean. `hl_edge.report` now uses 0.91 (`FIRM_VAR_SR`), and `trial_sharpe_spread` recomputes it from this log. A test fails if the log stops supporting it.

**2. Costs from units rather than weights.** A book holding yesterday's units sees its weights drift with prices, so keeping constant weights takes trades that a cost on weight changes misses. Priced from yesterday's units carried through the day's returns, before the volatility scale:

| Book | Cost a year, as built | From units | More | Turnover a year |
|---|---|---|---|---|
| Carry | 1.22 %, 1.13 % | 1.36 %, 1.28 % | +0.14 points | 10.0x to 11.1x |
| `unlock_blend` | 0.44 %, 0.47 % | 0.63 %, 0.66 % | +0.18 to +0.19 | 3.9x to 5.5x |
| Netted | 1.52 %, 1.43 % | 1.75 %, 1.65 % | +0.22 to +0.23 | 12.6x to 13.8x |

Development then holdout. Small, as the review estimated, and scaled up by the volatility target in the books as run. Not changed in the backtests, as the forward ledger prices real unit trades.

**3. Idle cash earns.** Under portfolio margin the venue lends idle USDC, at 3.14 % a year on 2026-11-08 (borrow 5 %, use 70 %). `hl_core` holds a third of equity in HYPE spot, so about two thirds is idle, worth about **+2.1 % a year** that no score counts, against the review's 3 to 8 % planning range for that book. The stacks put all equity in HYPE and borrow for their isolated legs, so they earn none and pay instead. `hl_status` now shows each runner's idle or borrowed cash and its rate, and the runner caches the rates daily in `state/hl_core_exec/usdc_rates.json`. Whether USDC already backing cross positions is also lent is not confirmed by the venue's documents.

## 39. Safety pass on the order path (2026-11-08, no trial, nothing chosen)

A review of the runners, the Risk Officer, the operator controls and the hourly jobs, with a dry run of tonight's weekend on a copy of the stack's state and real data. Six faults were fixed, each with a test that fails on the old code:

1. **The fade could stay open into the week.** The Monday 04:00 exit went through the same review as the carry targets, which holds everything once they are 48 hours old. They come from Binance's archive and are already about 45 hours old when they arrive, so one late day kept every weekend leg open. The dry run showed it: status `held`, five legs still open. Stale targets now hold the carry and still close legs that are due out (status `exited`).
2. **A missed fade entry was chased.** If the 20:00 to 22:00 cycle was held, the saved legs were opened later in the night, after the markets reopen. Past the window, only legs already open are kept.
3. **The paper venues confirmed a limit on the same price.** `confirmed_halt` waits 20 seconds and reads again, but a PaperVenue keeps its prices for the cycle, so one bad print could trip a limit that stays until cleared by hand. Venues now have `refresh()`.
4. **The testnet venue could count the spot wallet twice.** Under a unified account, ccxt's `fetch_balance` returns the spot wallet, and the runner adds the spot wallet again, so equity and every order would be about double. The venue now reads `userAbstraction` at start and refuses any mode but `default` or `disabled`, or no answer. How portfolio margin reports equity still has to be seen on a testnet account before it is allowed.
5. **One bad command file could stop a book for good.** A command that was not UTF-8, or a `set` of a key the runner lacks, raised past the inbox, stayed in it and raised again every hour. It is now answered with an error and moved to `done`.
6. **Lock timeouts were shorter than the task limits** (25 minutes against 45 and 30), so a manual run could join a cycle still placing orders. They are now 50 and 35 minutes. The crypto book's day boundary also used the wall clock instead of the cycle's own.

Still open before any real money: no signed testnet order has been sent, the runner is not on a server, alerts are desktop pop-ups that need the PC on, and no book clears DSR at the search's own spread (section 38).

## 40. full_stack_max gets a paper order runner (2026-11-08, no trial, nothing chosen)

`stack_exec.hourly(maxed=True)`, state in `state/hl_core_exec/stack_max`. It runs `full_stack_c`'s capped carry, the HYPE hedge and the fade, plus trend (`trend_targets.json`), ML (`ml_targets.json`) and the macro book (its summary, mapped to perps with FXY flipped), each at 1.0 as cluster 138 registered. It differs from the scored book in one way: its carry is capped at 5 % a coin, as any real money must be. A sleeve whose file is missing or stale adds nothing, as in the score. Builder markets held by the macro book are not counted as weekend legs. Its own limits: gross 6, turnover 6, drawdown 25 %, day 8 %. On its first start it waits for the trend and ML files, which the scoring pass writes.

Dry run on real prices without trend and ML: 57 positions, margin use 0.71 on weekdays and **1.13 with the fade on**. So the biggest stack does not fit what its HYPE can back on weekends, before trend and ML are even added. This is the same finding as section 37, only larger. The fade's size inside a stack must be set before real money.

## 41. Every stack is cut to fit its margin (2026-11-08, no trial, nothing chosen)

`stack_exec.fit_margin`: before each trading cycle, every stack runner checks its margin use against what its HYPE can back. Over `MARGIN_CAP` (0.90), it cuts parts in order of their evidence: the fade first, then the added sleeves, then the carry. It never cuts the hedge, which backs the rest. Each cut is the largest scale that fits, found by bisection, and it is recorded in `last_run.json` as `margin_fit`. A limit pass cuts nothing. With no hedge the book rests on cash, which this model does not cover, so nothing is cut. Scored records are unchanged: this is the order runners only.

Dry run on real prices for the weekend of 2026-11-08: `stack_max` keeps 44 % of the fade (use 1.13 to 0.90), and `stack_n` keeps 79 % (1.01 to 0.90). Both are back to full size after the Monday exit. The margin model is still a model: the real figure needs an account.

## 42. The tape as its own source, and three meters (registered 2026-11-11, before running; no trial, nothing chosen)

Every downloadable history is spent, so the next evidence has to come from what only this system holds: its own tape, journals and testnet fills.
Four additions, none of which changes an order.

### Tape lab (`python -m apex.tape_lab`, `apex/tape_lab.py`, state/tape_lab)

Thirteen fixed signals per coin per hour from the recorded tape (taker flow, the five largest takers' flow, taker concentration, flow of wallets
whose last 72 hours of taking made money an hour later, book and touch imbalance, spread, premium, funding, open interest change alone and signed
by price, the hour's return, and a volume surge signed by price), on crypto perps and on builder markets apart. Each hour the top fifth is held
against the bottom fifth for 1, 4 and 24 hours at 7 bp a side. The design is in the module's docstring and was written before anything was
computed. Verdicts are read only at 28, 56, 112 and 182 scored days, at t 3.9 (the 5 % bar across all 832 reads): BOOK if a direction pays its
costs, TIMING if the 1-hour rank correlation is real but cannot pay them. A BOOK earns one registered cluster and a paper book; a TIMING signal
earns one registered test on the orders the stack sends anyway. Nothing else. It adds no trial until then. The hourly ticks build new hours and
score once a day; `hl_status` carries one line.

First pass, 6 scored days (137 hours, 4 gap hours), running figures that decide nothing: the largest 1-hour rank correlations are skill_flow
+0.037 (t 3.3) and premium -0.030 (t -3.2) on crypto. No verdict before day 28. The wallet signal is the one an outside preprint also studies
(below), which is a reason to watch it and not a reason to believe six days.

### Testnet gap (`python -m apex.live.testnet_gap`, `apex/live/testnet_gap.py`)

Splits the testnet copy's return against its paper runner over the same hours into testnet prices (testnet marks against mainnet on the legs really
held), tracking (what it could not hold: orders under $10, markets with no book, rounding), fees, slippage and a rest. 2026-11-09 05:03 to
2026-11-11 03:20 UTC: testnet -1.25 %, the paper book's price gain over the same hours -0.81 % (its journal -0.64 %); gap -0.44 % = testnet prices
-0.39 %, tracking -0.37 %, fees -0.08 %, slippage -0.11 %, rest +0.50 %. So the scoreboard's -1.12 % against +0.66 % compares different spans: the
paper runner earned its gain before the copy started. The copy is a plumbing check, not a performance record.

### Execution meter (`python -m apex.exec_meter`, `apex/exec_meter.py`)

The mainnet mid 1, 5, 15 and 60 minutes after every order in the runners' journals, signed by side, with the cycle as the sample, and the
turnover really traded. First reading, 6 to 10 cycles a runner: stack_max 178x equity a year, 15-minute markout -25 bp (error 23), 60-minute -26
(36); the other stacks -8 to -18 at 15 minutes with errors of 7 to 16. Negative means the price came back after the order, so the orders may be
early, which is the same drift reports/maker_exec_251 saw from the passive side. The errors are as large as the means and the runners' cycles
overlap. **Registered reading:** at 60 stack_max rebalance cycles on tape the 15 and 60 minute markouts are read once; at -3 errors or worse a
runner that waits is registered as one cluster and run on paper beside the live one. No order is delayed before that.

### The forward ledger verifies from any shell

`ledger_verify` looked for openssl only on the path. A scheduled task and a plain PowerShell window have no Git folder there, so every time-stamp
read as unverified and the scoreboard said DOES NOT VERIFY with 0 proven days. `openssl_path` now also finds the copy Git for Windows installs:
69 of 69 lines verify, 3.0 proven days. On those days the ledger has full_stack_b at -0.94 % and hl_core at +0.20 %, against scored records of
+3.34 % and +0.63 % over the same days; the ledger is the one to quote. The verifier is one of the hashed files, so the ledger notes the change.

### What was read outside, and what was taken (2026-11-11)

- NautilusTrader (v1.231, v2 release candidates): a Hyperliquid adapter with L2 books, all-dex asset contexts and order reconciliation, and
  queue-position tracking in its backtest matching. Nothing to port: APEX's order path already reconciles what it owns, and the tape replay in
  maker_exec is the same idea.
- hftbacktest: queue models from the most conservative (ours: no credit for cancels ahead) to probability models. Taken as a note for the
  30-day re-run of maker_exec: run a probability queue beside the conservative one, registered first.
- "Binance Leads, but Some Wallets Anticipate" (Research Square preprint, 2026) ranks Hyperliquid wallets by markout and tests persistence across
  split samples; Jia, Moallemi and Wang (AFT 2026) use the full on-chain record of orders to say who loses on a perpetual DEX. Taken: skill_flow,
  scored forward. Hyperliquid's own archive (s3://hl-mainnet-node-data, requester pays) holds past fills with wallets; that would give months of
  history for the same signal and needs an AWS account, which is the owner's call.
- "The Quarter-Hour Effect" (arXiv 2607.09426, six Binance perps 2021-24): trades, volume and absolute returns are about a quarter higher in the
  first 10 seconds of minutes 0, 15, 30 and 45; the predictable part is about 0.5 bp. Taken: the runners already send at :01 to :20 past, never in
  those seconds; keep it so.
- Hummingbot, freqtrade, Jesse, qlib and RD-Agent: funding arbitrage between venues (measured here as x_carry and term_carry, compressed),
  rule and ML strategy libraries (clusters 22 to 32, 57, 76, 211 to 237), and LLM factor mining on Chinese stocks (the idea mill does this, and
  its scores did not discriminate). Nothing new to test.

## 43. The forward desk: ranked wallets' positions, a pretrained price model, and a learner refitted daily (registered 2026-11-11, before running; no trial, nothing chosen)

The owner asked for what the open-source field does best, combined. Read this time, not searched: the Kronos repository and paper, hftbacktest's
GLFT and queue tutorials, FreqAI's feature pipeline, and the public Hyperliquid bots (market makers, grid bots, copy traders). What those have
that APEX lacked is three things, and each is built here as a source that writes its signal down before the outcome. None changes an order.
Full designs are in each module's docstring, written before its first run.

### Wallet book (`apex/wallet_book.py`, state/wallet_book)

Cluster 39 rebuilt positions from fills and could not separate skill from what all large wallets held. The venue serves any wallet's open
positions and liquidation prices now and no history of them, so they are recorded hourly from today. Cohort, rebuilt weekly from the public
leaderboard: eligible is $100,000 of account value and month volume at most 50 times it (above that it is a market maker); `ranked` is the 150
with the largest month PnL and positive all-time PnL; `big` is the 150 largest of the rest, the control cluster 39 lacked. Signals on crypto
perps: `ranked_pos` (mean signed position over account value, clipped at 3), `ranked_chg` (its 24-hour change), `edge_pos` (ranked less big).
A snapshot started in hour s is the signal at the close of hour s, never earlier. A fourth signal, shorts less longs within 15 % of liquidation,
was registered and dropped on coverage before any return was read: the first snapshot had it on 2 coins. The prices stay recorded.

### Price model (`apex/kronos_fwd.py`, state/kronos_fwd): built, off until the owner switches it on

Kronos-small (AAAI 2026, MIT licence), pretrained on 12 billion candles from 45 exchanges, zero-shot, on the last 400 finished hourly candles
of each taped coin, every fourth hour: `k4` and `k24`, the predicted 4 and 23 hour moves after the hour already running. It cannot be
backtested here, because its training data may hold any past candle; forward it can. Running it executes the cloned repository's code
(data/models/kronos-src, commit 67b630e), which this session was not permitted to do, so `python -m apex.kronos_fwd enable` is the owner's switch.

### Learner (`apex/tape_learner.py`, `apex/tape_micro.py`, state/tape_learner)

Inputs: the tape lab's 13 signals, 12 microstructure readings from the 1-second quotes and the trades (touch order-flow imbalance, size-weighted
mid, realised volatility and its skew, the last 15 minutes' return and flow, a unit-free Kyle slope, an Amihud ratio, per-minute VPIN, large-trade
share, depth, trade size), the wallet signals and the price model's when they exist. Each input and each target is ranked across the hour's
eligible coins (qlib's CSRankNorm). A ridge and a gradient-boosted model per universe and per horizon (1, 4, 24 hours) are fitted at each
00:00 UTC on rows whose target was complete before then (purged), last 60 days, recency-weighted (FreqAI's weight factor 1), saved, and never
refitted; each hour's prediction is written once. No search over settings, no model selection, no neural net.

### Scoring (`apex/fwd_desk.py`, state/fwd_desk)

The tape lab's scoring, unchanged, at the same bar and looks: 66 reads at four looks on top of the lab's 832 make 1,096, and t 3.9 still holds
the chance of one false verdict among them near 5 %. Each signal's 28 days count on its own record. A verdict earns one registered cluster and a
paper book. The learner's hours before today were predicted after they happened by models fitted only on earlier hours; they count as the lab's
first six days count. The hourly ticks record, learn and score; `hl_status` carries the lines.

### What was read and not taken

- hftbacktest's GLFT market maker and Hummingbot's and the public Hyperliquid market-making bots: a quoting model needs a queue position this
  tape (1-second quotes, 10-second books) cannot give, and reports/maker_exec_251 already measured that resting at the touch here loses to adverse
  selection at the base maker fee. Not registered. It would need the venue's L4 feed or a rebate tier.
- FreqAI's dissimilarity index, SVM and DBSCAN outlier removal: built for raw indicator inputs; ranked inputs have no outliers.
- Copy-trading bots (mirror one wallet's fills): one wallet is a sample of one; the cohort signals above are the testable form.
- Grid and DCA bots (OctoBot, perplobster): rules without a claim that can fail; clusters 22 to 32 cover their family.

### First run, 2026-11-11 (running figures that decide nothing)

Wallet book: first snapshot 06:00 UTC, 300 wallets, 2,378 open positions, `ranked_pos` on 119 coins. Learner: 142 tape hours of micro readings
built, models fitted for three days (2026-11-08 to 11-10; earlier days had under 48 finished hours), 73 hours predicted, 2 to 3 scored days a
cell. The 1-hour books lose 300 bp a day or more after costs, as every hourly book here has; the 1-hour rank correlations are -0.014 (ridge) and
+0.016 (gbm) on crypto. The ridge leans most on premium (against) and skill_flow (with), the two signals the tape lab's running figures also put
first. No verdict before each signal's day 28. Price model: not run. Tests: tests/test_fwd_desk.py, 11.

## 44. A timing model on minutes, used only to decide when an order goes (registered 2026-11-11, before any minute was built; no trial, nothing chosen)

The owner asked for anything missed. Checked first and not repeated: the venue vault's inventory (clusters 38 and 41 closed it: "no further
variant will be tried"). What was missed is a use, not a signal. Every 1-minute study here (clusters 22 to 28, 210, 212, 213) tried to trade its
prediction and paid the spread. A prediction too small to trade can still decide when an order the stack sends anyway goes out, at no cost:
stack_max trades about 178 times its equity a year, so 2 bp a trade is 3.5 % a year, more than any signal found since `carry_cap`.

`apex/tape_timing.py`, state/tape_timing; the design is in the docstring. Minute bars from the tape. Fifteen inputs at the end of each minute:
return, taker flow and touch order-flow over 1, 5 and 15 minutes, touch imbalance, size-weighted-mid gap, spread, the universe's median 1 and
5 minute return, and how far the coin lags it. Targets: the next 5 and 15 minutes in volatility units. A ridge and a gradient-boosted model per
universe and target, pooled over coins, fitted at each 00:00 UTC on the last 14 days of finished minutes, saved, never refitted.

- **Reading 1 (TIMING-M):** the daily correlation of prediction with outcome, at 28, 56, 112 and 182 scored days, |t| >= 3.9, one sign in both
  halves. 8 cells at four looks: 1,128 reads with the lab and the desk, and the bar stays.
- **Reading 2 (the use), read once** when section 42's execution reading falls due at 60 stack_max rebalance cycles: wait 15 minutes when the
  crypto ridge's 15-minute prediction is against the order's side, otherwise send now. Saving = the 15-minute move in the order's favour on the
  orders that waited, in bp of all dollars traded, per cycle. At 3 standard errors above zero a runner that waits by this rule is registered as one
  cluster and run on paper beside the live one. No order waits before that.

The price model of section 43 is still not run: the session's permission check refused to execute the cloned repository twice, the second time
after the owner said to. It stays the owner's two commands.

## 46. Desk books: seven daily paper strategies on sources with no history (registered 2026-11-11, before the first decision; no trial until a look)

The owner asked for strategies, not only signals. `apex/desk_books.py`, state/desk_books; the design is in the docstring. Each is the tradable
form of a source no backtest can reach, so there is no backtest of any of them. One decision a UTC day from the 23:00 reading, crypto perps,
half the book long and half short at equal weight, live mids from the venue at the decision, 7 bp on every dollar traded, the tape's funding
charged. A coin is bought in the top fifth and kept until it leaves the top two fifths (shorts mirror it), so a coin at the edge of a rank is
not traded in and out.

| Book | Signal |
|---|---|
| `whale_follow` | what the 150 ranked wallets hold, over their account values |
| `whale_edge` | the same less the 150 big wallets: skill net of what all large money holds, the question cluster 39 left open |
| `whale_fresh` | the 24-hour change in what the ranked wallets hold |
| `whale_breadth` | ranked wallets long a coin less those short it: how many, not how much |
| `informed_flow` | 24 hours of net taking by wallets whose recent taking made money, less that of wallets whose taking lost |
| `learner_day` | the learner's 24-hour ridge prediction |
| `desk_blend` | the mean rank of the six, a coin needing three |

Reading at 28, 56, 112 and 182 daily returns: CANDIDATE at t 3.9 with both halves positive, which earns one registered cluster and a paper order
runner; FLAT at 182 otherwise. 28 more reads: 1,156 in all, and the bar stays. The first decision is the first midnight the recorder covers:
on 2026-11-11 it had missed 21:00 to 01:00 UTC, and a book does not start from a reading it does not have.

## 47. Declared flow and four gates: sources found by a scout pass (registered 2026-11-11, before any order or flag was matched to a price)

A scout pass read the venue's unused request types and outside public endpoints, and checked each against this file. What survived:

### Declared TWAP orders (`apex/declared_flow.py`, state/declared_flow)

A TWAP order on Hyperliquid is public the moment it starts: coin, side, size, length. It is the only flow that says what it will do for the
next hours. A third party's index of the chain (api.hypurrscan.io/twap/*) lists about a day of them and nothing serves their history, so they
are recorded hourly. One snapshot: 570 orders in 23.6 hours, 373 on main perps over 48 coins, 93 of at least $100,000, 18 of at least 1 % of the
coin's day volume. Signal `twap_ahead`: signed dollars still scheduled over the next 4 hours, from orders seen before the hour's close, over
4 hours of the coin's usual taker volume; reduce-only orders and spot left out; cancels are not in the feed, so an order is taken to run its
length. Scored by the forward desk on crypto, held 1 and 4 hours, with the timing cell. Book `twap_follow` joins the desk books of section 46
on their daily clock, with the next 24 hours of declared flow. 6 more reads at four looks: 1,184 in all, and the bar stays. Likely outcome:
TIMING, as everyone reads the same feed and a visible TWAP's lasting impact is known to be small.

### Gate recorder (`apex/gate_recorder.py`, state/gates): record only

Upbit's warning and caution flags per market, Upbit's deposit and withdrawal state per currency, Binance's deposit and withdrawal switches per
coin and network, and Binance cross-margin's borrow rate and limit per asset. None serves history. Nothing is tested before 2026-12-09: on that
day events are counted without reading a price, and a rule is registered only for a source with at least 30 events on taped coins. The two
candidate rules are fixed in the module now so the count cannot shape them.

### Checked and not taken

Options (Deribit and Binance options do not answer from this machine). `predictedFundings` (funding, clusters 46 and 239). The venue's stats
backend (stale since April). A global liquidation feed (none is public). Deploy auctions, validator votes, open-interest caps, the HYPE unstaking
queue, large bridge deposits, Binance's lending rate (each under 10 events a month, or a family already closed).

First poll, 07:11 UTC: 423 opening perp orders listed, 421 still running on 79 markets. The index lists running orders, not a day of history, so
an order shorter than the hour between polls can be missed. Gates: 881 Upbit markets, 396 wallets, 1,447 Binance coin-networks, 494 borrow rates.

## 45. Faults in the scored record of the builder-market books, found from the ledger gap (2026-11-11, no trial, nothing chosen)

The time-stamped ledger had `full_stack_b` at -0.74 % over three days where its scored record said +3.34 %. Traced:

- **A forming bar scored as closed.** `xyz_shadow.refresh` fetched bars once a UTC day and stored the 4-hour bar still forming, with its price so
  far as its close. `hl_xyz.load` cut unfinished bars by the clock at load time, so hours later it admitted that stored bar as final. On Monday
  2026-11-09 the 00:00 bar was read minutes after it opened, when the fade's legs stood near their best, and the weekend fade was frozen at
  +272.9 bp. On closed bars it is +53.0 bp. The tape confirms it: exit at 00:06 gives +3.3 % before costs, exit at 04:00 gives +0.7 %.
  Fixed: only closed bars are stored, and a stored bar newer than the last closed one is dropped at merge.
- **A day frozen while it could still change.** `twin_gap`, `lever_gap` and `premium_fade` sum 4-hour bars by UTC day and the run day was appended
  with the bars closed so far. `xyz_carry` and `xyz_crowd` read their newest day as closed, because it has no next price, and were charged a full
  liquidation each run (about 3.8 bp a day). Fixed: `xyz_shadow.settled` appends only days that can no longer change.
- **Repair.** state/fund/hl_shadow was copied to state/fund/hl_shadow_before_fix45, every bar fetched again, and the affected days rescored from
  closed bars. `weekend_fade` +2.73 % to +0.53 %; `full_stack_b` +3.91 % to +1.16 % over its days; `full_stack_max` +5.83 % to +3.07 %;
  `lever_gap` -0.27 % to -1.28 %. Every stack that holds the fade moved by the same 220 bp on 2026-11-09. The ledger was never wrong.
- **What still separates ledger and score for `full_stack_b`** (3 days, -155 bp, itemised to zero by an audit pass): the runners hold the fade
  at 0.27 of its scored size (-39), entered at 20:07 after prices had moved 1 to 2 % in seven minutes (-23), the INIT short (-55 across weights,
  late targets, drift and funding), build costs on day one (-18), and smaller items.
- **Checked and left alone: the fade's entry time.** Last weekend the whole move came between 20:00 and 20:07 UTC. On the seven earlier weekends
  the 15-minute candles reach, the same legs entered at 19:00, 20:00, 20:15 and 21:00 earned 1.52, 1.54, 1.45 and 1.38 % on average. One weekend
  is not a pattern, and the runner's entry is unchanged.

**Open, for the owner (not fixed):** `hl_shadow.refresh_carry` gives a signal and a funding series only to the 65 largest coins by volume on the
run day, and rescoring every past day with that day's list. A coin that enters the list after a squeeze (INIT) is written into past days at a
smaller weight than the targets of those days held, which flattered the score by about 36 bp in three days; held coins outside the 65 earn no
funding in the score. And the fund's cached hourly panel can admit a bar stored while forming when the paper book misses an hour (once in 167
cycles, no orders that time).

## 48. Three more desk books, and the hourly cache stores closed bars only (registered 2026-11-11, before the first decision of any desk book)

The price model ran for the first time on 2026-11-11 (149 coins in 26 minutes on CPU, inside the hour) and now forecasts every four hours, so it
can carry a book. No desk book had decided yet when these were added: the journal was empty.

- `kronos_day`: the Kronos 24-hour forecast (k24), the newest one made in the 3 hours before the 23:00 reading (the 20:00 forecast). The forecast
  is 4 hours old at the decision and nothing is done about that; it is the design.
- `gbm_day`: the learner's 24-hour gradient boosting prediction. `learner_day` is the ridge; this is the same inputs through a non-linear model.
- `kronos_whale`: the mean of `kronos_day` and `whale_follow`, each ranked across coins to [-0.5, 0.5], a coin needing both.

None joins `desk_blend`, which stays the six signals of section 46. Same clock, band, prices, cost and reading as section 46. 11 books at four
looks: 1,196 reads with the lab, the desk, the timing model and declared flow. The bar stays at 3.9.

**Fault closed (the second open item of section 45).** `HyperliquidFeed.candles` wrote the bar still forming into data/live_hl. The paper book
itself cut it, and the venue returns the bar that spans the start time, so the next hourly fetch replaced it: 2,400 stored bars of six coins were
compared with the venue on 2026-11-11 and none differed. The exposure was a reader of the cache after a missed hour. The cache now stores closed
bars only; the function returns what it returned before.

**Still open:** `hl_shadow.refresh_carry` scores a day with the 65-coin list of the day it runs. Days already stored are frozen, so from here it
touches only the newest day, a day late at most. It needs a stored list per day to close, and is left for the owner.


## 49. Carry provenance and final-day audit (registered 2026-11-11, before audit comparisons)

Audit only, no new signal or verdict read. Preserve each observed carry input universe by UTC decision day; never relabel a list captured today as known on an earlier day. Keep cached premium histories available even after a coin leaves the collection list, and collect funding for every priced coin rather than only today's top 65. Existing scored files and the time-stamped forward ledger are not rescored. Missing historical membership stays explicitly unavailable. Tests must change later liquidity ranks without changing earlier stored membership. Any comparison runs read-only in memory; any saved summaries replaced are backed up first. Compare stored tape summaries with final-day aggregation only, report scored-day changes and whether any verdict was affected. Desk live price gaps refuse the decision and retry; they never silently remove held P&L or one side of a proposed book.

## 50. Execution attribution diagnostic (registered 2026-11-11, before tape replay)

Read-only diagnostic on all existing successful testnet perp fills: both fill- and notional-weighted slippage, coin contributions, and first-to-last fill spans per cycle. Replay identical sizes and sides against the last mainnet BBO/L2 snapshot at or before each fill, with maximum ages 2 seconds / 15 seconds. Report spread, depth and missing/insufficient-depth coverage explicitly. Mainnet tape cannot establish testnet spread or counterfactual savings. No fitted parameter, cost assumption, order policy, trading hypothesis or verdict changes; zero new verdict reads.

## 51. Observed abandoned TWAP demand (registered 2026-11-11, before first live payload)

New public source: native Hyperliquid twapHistory, independently documented by the nktkas/hyperliquid SDK and userTwapHistory websocket schema. Poll only wallets already observed by declared_flow, at most 40 per hour, oldest successful poll first. Preserve raw snapshots, completion times, actual executedSz/executedNtl, and terminal status. Disappearance is never a cancellation. Dedupe by wallet, TWAP identity, status and event time. Ignore reduce-only/spot/impossible sizes and events before recorder start or after observation.

Separate daily paper book `twap_abort`: minus signed unfilled quantity of explicit terminated/stopped/error orders observed in the preceding 24 hours, valued at decision mid / taped 24-hour taker notional. Only nonzero observed abandoned-demand coins carry a signal; at least 12 eligible crypto perps or flat. Latest poll must complete within 2 hours of the reading, with at least one success and no failed/malformed wallet responses; missing source means no decision for this book, not a zero signal. Existing scheduled-flow books and the six-member blend stay as registered. Same daily clock, rank entry/holding band, live mids, 7 bp per dollar traded and recorded funding as section 46. Start from first eligible observation, never backfill.

Four new reads at days 28, 56, 112 and 182: total 1,200 (previously 1,196), t >= 3.9 and both halves positive. No verdict read now, no capital or orders. Sparse events may leave this book flat throughout; no threshold will be relaxed. Risk: cancellation may be repricing after news, not abandoned information.

### Section 49 implementation and observed impact

`carry_universes` now freezes a top-65 collection list per closed signal day in `data/hl/live/carry_universes`. Legacy dates are explicitly labelled `cached_volume_reconstruction`, captured now, not represented as observed then. First stored set: one recent day and 145 reconstructed days through 2026-11-10, on 179 cached coins. Cached premiums remain readable after a coin leaves today's top 65. Cached delisted names stay in the price panel. Funding is requested for every priced coin; a day requires 24 distinct finite hourly settlements, and missing held-day funding raises rather than silently becoming zero. The scoring tick reports the failure instead of writing a fabricated result. Snapshot publication uses a complete, fsynced temporary file and an exclusive hard link, so competing ticks cannot replace or read a half-written observation.

Read-only membership comparison (`reports/carry_provenance_49/report.json`): November 5-6 originally selected MET/ZK where today's list selects INIT/RUNE; November 7-8 selected OP/ZK instead of INIT/RUNE; November 9 selected ZK instead of PENDLE. This establishes historical membership drift, not the authentic historical position or its return. **Existing published figure change: 0 bp**; no historical score was repaired or rescored. The roughly 36 bp concern recorded in section 45 is not claimed as a measured correction here. Historical membership and unavailable premium observations cannot be recovered honestly. The time-stamped ledger remains the sole performance record.

## 52. Final-day and desk accounting faults (2026-11-11, no new reads)

Four reproduced faults: tape/forward-desk `daily` admitted a UTC day after 12 hours while it could still change; desk decisions silently dropped missing or invalid live marks; missing funding coins/hours/rates became zero; desk totals omitted initial build costs already charged in journal equity. Final-day aggregation now waits for the next observed date. Invalid marks and incomplete funding return explicit refusal statuses and append no decision. Desk totals use the recorded equity including entry cost. These are accounting corrections, not changes to registered signal, holding band, costs or verdict bar.

Failing regressions were observed before fixes. In-memory actual comparison (`reports/desk_audit_20261111.json`): 78 tape cells and 27 forward-desk cells, newest observation 2026-11-11 10:00, **zero numerical/day/verdict changes** because the newest day had not reached 12 hours. No desk journal existed, so all desk historical figure changes are zero. A synthetic entry followed by +1% reports +0.9293% rather than +1.00%, a 7.07 bp correction including compounding. No journal, verdict file or forward ledger was rewritten; no state was rescored. Missing tape may now block a desk indefinitely, which is reported rather than priced as free funding. The tape lab itself retains its registered price-minus-trading-cost design, which omits funding and drift in units; it is not an economic net-return record.

## 53. Published carry days survive later refreshes (2026-11-11, no new reads)

Review of section 49 found that fixing membership alone was insufficient: `hl_shadow` still overwrote its daily histories, including core/PM/turbo/ML/unlock/netted books, on each simulation. A regression changed earlier carry inputs and observed a published PM day change from +0.00173 to -0.0173. All daily writers now use `save_daily`: preserve the published prefix, append only strictly later dates, atomically publish under a shared OS lock, and compute verdicts from the stored prefix. A refresh cannot silently rewrite history or add a day inside an already published span. This preserves known faulty old scored figures as legacy diagnostics; it does not rehabilitate them as performance. Targets remain built from current registered rules. The immutable forward ledger is untouched and will record the changed code hash normally.

Actual historical figure change: **0 bp**. No historical daily file was rewritten during this work, so no state repair backup was needed. Any future deliberate correction requires a separate backup and explicit impact report; this writer does not implement one. Interrupted universe JSON publication and missing/partial held funding also received failing regressions before their fixes.

### Section 50 measured result and wiring

`python -m apex.live.execution_audit --output reports/execution_audit_50.json` measured 102 testnet fills, $1,690.63: +6.4949 bp per dollar and +6.4285 bp per fill. Mainnet replay covers 51 fills / 52.998% of dollars: 2.88217 bp sweep against a fresh quote, split into 1.25817 bp same-book spread, 0.00045 bp depth beyond the touch and 1.62355 bp asynchronous book/quote movement. Missing coverage is not assumed cheap. Cycle-to-fill-log delay: median 33.445 seconds, maximum 57.471 seconds. The cached decision mid, sequential order loop and optional fee lookup conflate spread with reference aging; the fill log timestamp is after the response, not an exchange arrival timestamp. Old recordings cannot identify the testnet spread/drift split.

The tiny order sizes show no material mainnet depth cost on covered observations, so slicing them is not supported as an improvement. No measured savings claim, execution-policy change, fee/slippage assumption change or new verdict read follows. No extra per-order HTTP request was added, since it would itself delay execution. The registered 60-cycle timing experiment stays intact. Full report: `reports/execution_audit_50.md`. Incremental attribution runs through both hourly ticks with a 10-minute process limit and appears in `hl_status`. Existing strategy figure change: zero.

### Section 51 operational result and sources

Native TWAP lifecycle recording, source availability alerts and the separate twap_abort daily paper book are wired through fwd_desk in both existing ticks. The previous eleven books and blend retain their definitions. Missing lifecycle skips only this book, allowing a later same-day retry without duplicate decisions; healthy sparse coverage is flat. An OS lock prevents overlapping polls, requests are paced, and HTTP429 stops the poll. No new task or service was installed.

The endpoint schema was confirmed, but an existing test initially lacked a mock for the new recorder and made extra public polls during concurrent tests. That was corrected; 37,575 archived lifecycle events remain, including history explicitly excluded from pre-recorder signals. The latest real poll had 38 failures / 40 requests (HTTP429), and is unavailable for decisions. The next existing hourly tick is the operational check of pacing; no success is claimed in advance. No paper-book decision or performance evidence yet.

What was read, kept and rejected is itemised with primary links in `docs/TWAP_LIFECYCLE_SOURCES.md`: native venue/SDK lifecycle schema retained; OrderFlow's CVD/footprint library rejected as already covered; October 2026 *From Alpha to Execution* abstract retained for urgency/impact accounting, its modelled schedule savings rejected as unvalidated here. Abstract only, not a full-paper replication. Research/source reads created no performance looks; the one new book reserves four looks, total **1,200**, t **3.9**, both halves positive, days **28/56/112/182** only.

**Section 52 follow-through:** the same unscored opening cost was also absent from the verdict t-statistic, even after the displayed total was fixed. A 28-interval synthetic record reproduced this (t about 2.4e16 instead of 38.96 with its opening cost included). Unscored opening cash flows now compound into the next scored holding interval; days, cost rate and threshold are unchanged. Turnover includes build costs too. Actual figure impact remains zero because no desk journal exists.

## 54. Exit trading costs remain charged when a tape book goes flat (registered audit 2026-11-11, before comparison)

Audit only, no new reads or rule changes. A synthetic disappearance of all signals after entry showed `book_returns` masking the next hour's liquidation cost because held weights were zero. Correct behavior retains a cost-only exit row at the registered 7 bp, with no invented price return. Regression first, then fix; existing stored summaries and verdict files will not be rescored during this audit. Historical state figure changes are zero unless explicitly measured and reported.

**Additional review scope being closed:** native lifecycle events must be available only after the whole polling batch completes; decision ranks must value abandoned units at actual decision mids as section 51 registered. Pre-existing lifecycle rows without a batch completion timestamp remain archived but unavailable. Durability recovery must back up an incomplete JSONL tail and preserve valid prefixes; malformed complete lines cause explicit alerts. No economic performance claim follows.

## 55. Ledger collection refuses incomplete funding; status is read-only (2026-11-11, no new reads)

Synthetic failures showed an empty successful funding response being stamped as zero, 501 hours truncated at the endpoint's 500-row cap, and a status check truncating a torn ledger tail. Funding collection now pages with monotonic progress, validates finite rates and expected hourly settlement coverage, and refuses a new line when coverage or a settlement price is absent. An interval wholly inside one hour correctly needs no settlement. At an exact hour boundary, refusal until publication completes is conservative. Status/due reads preserve all bytes; only the explicit writer performs its existing backed-up torn-tail recovery. Registry, costs and prior lines are unchanged.

`python -m pytest -q tests/test_ledger.py tests/test_hl_status.py`: **68 passed in 4.62s**. Read-only actual audit: 77 lines, 4,850 held-coin intervals, 5,124 expected settlements, 5,124 recorded, zero missing. Ledger bytes compared unchanged. Historical value corrections: **0**. Offline verification cannot prove source completeness by itself; these guards establish completeness before new lines are stamped.

**Operational attribution alert:** stale or missing execution-report build timestamps now alert after three hours; UTC-aware report timestamps are normalised before age checks. Targeted tick/status verification: **46 passed in 2.59s**. No trading rule or execution policy changed.

## 56. Two cohorts no signal read: fresh wallets and levered wallets (registered 2026-11-11, before any value of either was read)

A strategy-gap sweep (reports/strategy_gap_20261111.md, git-ignored) set the system's inventory against the usual crypto-perp and open-source
families: 19 paper strategies running, about 95 forward records, about 230 closed clusters. Every family named was covered under some name, closed,
or blocked by data this machine cannot reach (option skew: Deribit; Coinbase premium: certificate failure; exchange netflows: paid). The two gaps
are cohorts the recorders already collect. Not drafted from the sweep: macro_day (a backtest of a family with a poor record here, sec 34),
outcome_drift and expiry_week (low plausibility).

- `fresh_flow` (apex/fresh_flow.py): net taking per coin by taker wallets first seen on the tape in the last 7 days (wallets taking $1,000 or more
  in a coin-hour, the tape lab's floor), over the hour's taker notional. Undefined before 2026-12-04, when the tape holds 28 days. Scored by
  fwd_desk on crypto perps at holds 1, 4 and 24 with the timing cell; desk book `fresh_fade` is minus its 24-hour sum. First build: 149 hours,
  63,035 taker wallets; no value shown.
- `lever_fade` (wallet_book.lever_tilt, desk book only): each recorded position weighted by its notional times its wallet's leverage (all notional
  over account value, clipped at 9), signed, over all notional in the coin, and minus that; 5 holders. Both cohorts of the wallet book.

Same clock, band, prices, cost and looks as section 46. Reads: fresh_flow 3 holds and the timing cell at four looks (16), two books at four looks
(8): 1,224 with all earlier reads. The bar stays at 3.9.

**Desk funding gaps (amends section 52).** Section 52 made a missing tape funding hour block a decision. The window starts at the previous decision
and never moves, so one recorder gap inside a held day (the tape covers 97 % of hours) would block all books for good. A missing hour is now
charged the coin's mean recorded rate over the hours held, a coin with none recorded is charged nothing, and every such coin-hour is counted in
the journal (`funding_estimated_h`). A missing mid still blocks, as section 52 set; a held coin delisted would need the owner.

**Review of the Codex pass (sections 49 to 55), 2026-11-11.** Five faults fixed, each with a test: the ledger's new funding check could refuse for
good after a settlement the venue never published or for a held coin with no mid (now refuses only while the hour is under 2 hours old); an empty
funding response for an uncached coin crashed hl_shadow; a coin delisted mid-day, or a PC outage over 12 days, raised carry_score errors for good;
funding_missing_latest listed delisted coins forever; score_ml saw NaN where its registered inputs had zero. The TWAP lifecycle poll now stops on a
connection failure instead of waiting out 40 wallets. The ledger wrote every hour through the change (seq 77 at 12:07 UTC).


## 57. Desk and carry robustness (2026-11-11, no new reads)

A coin a desk book held that the venue stops listing (absent from allMids: delisted or renamed) stayed in yesterday's weights and blocked
all 14 books for good. Such a coin, if no book's new target wants it, is now closed at its last finite tape close at or before the decision,
with the normal 7 bp cost, and the journal line lists it under closed_unpriced. No tape close, or a mid present but invalid (a transient glitch),
still blocks as before; signals, band, cost and the twap_abort mid check are unchanged. hl_shadow.carry_universes published each day's list by
hard link, which fails on filesystems without them; it now falls back to an atomic rename of the complete temp file, still never replacing a
day already saved.

## 58. The price model runs beside the tick, not inside it (2026-11-11, operations only, nothing scored changes)

An operations audit of the last 24 hours found the hourly "APEX fund" task killed at its 45-minute limit at 12:51 UTC: on a forecast hour the
desk step (Kronos, about 26 minutes on CPU) started 8 minutes in and ran past it, so execution_audit, testnet_gap, committee, memo and hl_health
were skipped that hour and the lock was left for the next tick to clear. The 08:00 forecast hour had finished with 6 minutes to spare.
Fixed twice over: the desk step now runs last in scripts/fund_tick.py, and the forecast is started as its own detached process
(`python -m apex.fwd_desk kronos`, log in logs/kronos_fwd.log) with a running mark that a later tick honours for 3 hours and then treats as
dead. The model, its settings, its clock and the rule that a forecast finishing in the next hour is discarded are unchanged.

Also found, for the owner: the PC restarted at 21:44 UTC on 2026-11-10 and the tasks run only while the user is logged on, so nothing ran
until 01:25 (book, ctx and bbo tape missing 22:00 to 00:59; trades complete). The 10-minute outcome recorder (`python -m apex.hl_outcomes
record`) died at that restart and keepalive.ps1 does not restart it.

## 59. The price model had been forecasting with dropout on (2026-11-11, before any read of it)

Found while making it faster: huggingface_hub 1.8's `from_pretrained` no longer puts a model in evaluation mode, so Kronos ran in training mode,
with dropout of 0.1 to 0.25 and the second-stage cross-attention seeing only the first context position. The authors' code, and section 43's
registration ("the published model, zero-shot"), mean evaluation mode. Fixed: `predictor()` sets both the model and the tokenizer to eval. The
three forecasts made in training mode (2026-11-11 07:00, 08:00 and 12:00) were moved to state/kronos_fwd/preds_train_mode and are not scored;
the record starts again with the 16:00 forecast. No look had been reached and no value of them had been read against returns.

Speed, with what is forecast unchanged: 32 threads, two coins a model call, candles fetched in a thread while the model runs, and in eval mode a
key/value-cached decode that gave the published loop's k4 and k24 on two seeds. 8 coins took 18 seconds end to end, most of it fetching (149
coins: about 5 minutes, from 26). Every coin's 24-hour forecast was up 4 to 12 % on 2026-11-11 13:00 (BTC +5.4 %); the model normalises each
series over its 400-hour window and the market had fallen across it. The signals are scored by rank across coins, so a common drift does not
enter a book.

## 60. Vault book: HLP and the largest user vaults, recorded hourly (registered 2026-11-12, before any value of either signal was read)

The wallet book (section 43) records 300 leaderboard wallets. Vaults are a separate cohort it does not see: HLP, the venue's own market maker,
and user vaults run by a leader with followers' money. The public API serves a vault's open positions now (clearinghouseState on the vault
address) and its account value history (vaultDetails), but no history of its positions; fills reach back only so far and carry no account value.
A vault position that was not recorded cannot be downloaded later, so `apex/vault_book.py` records them from today and nothing is scored until
four weeks exist.

- **Cohort**, rebuilt from the public vault list (`stats-data.hyperliquid.xyz/Mainnet/vaults`, one read-only GET of about 14 MB, 9,478 vaults on
  2026-11-12) when the last cohort is 7 days old, using only what the list says at that moment. `hlp`: the HLP parent and every child the list
  names under it (relationship `parent`, childAddresses): 8 addresses on 2026-11-12. `user`: the 50 vaults with the largest TVL among those with
  relationship `normal`, not closed and TVL of $100,000 or more (77 qualified; the 50th held $146k; the 50 held $74.0M). Ties by address. A
  failed download keeps last week's cohort; with none, the hour stores nothing.
- **Snapshot**, once an hour: each vault's open main-dex perp positions (coin, szi, signed position value, entry price, leverage, unrealized PnL)
  and its account value, which is its TVL at that hour. Stored under `state/vault_book/snaps/<date>/<HH>.parquet` at floor(start), known at the
  close of that hour; cohorts under `state/vault_book/cohorts/`. A second call in the same hour does nothing. An hour in which any HLP address,
  or more than half the user vaults, went unread stores nothing, and the file is written whole or not at all. Cost: 58 clearinghouseState
  requests of weight 2 an hour at 2 a second (about 30 to 40 seconds), plus the one list download a week. First live record 2026-11-12 01:00
  UTC: 58 vaults, 1,307 positions on 179 coins (HLP 354 positions in its two active strategy vaults; user vaults 953 positions, 48 of 50
  holding something), 57 seconds with the list download.
- **`vault_pos`**, per coin per hour: the mean over user vaults read that hour with account value of $1,000 or more of signed position value
  over account value, clipped at 3 either way; a vault without the coin counts 0. Needs 5 user vaults holding the coin, as the wallet book's
  MIN_HOLDERS (75 coins qualified in the first snapshot, a coverage count, not a return).
- **`hlp_pos`**, per coin per hour: HLP's net signed position value in the coin, summed over the parent and all children, over their summed
  account value. HLP takes the other side of takers, so its inventory is the mirror of net taker flow that the venue has not yet laid off. A coin
  HLP does not hold in a recorded hour is 0. No minimum count: it is one book.
- **DEFINED_FROM 2026-12-10 00:00 UTC.** Both signals are NaN before then and in hours not recorded; nothing is carried forward and no value is
  shown before that date.

Scored by fwd_desk on crypto perps at holds 1, 4 and 24 hours with the 1-hour timing cell, both directions tried at a look, on the tape lab's
eligibility, cost and looks. Verdicts are read only at 28, 56, 112 and 182 scored days (2027-01-07, 2027-02-04, 2027-04-01, 2027-06-10), at
t 3.9 with both halves positive: BOOK if a direction pays its costs, TIMING if the 1-hour rank correlation is real but cannot pay them. Reads:
2 signals x (3 holds + the timing cell) x 4 looks = 32; the running total goes from 1,224 (section 56) to 1,256. The bar stays at 3.9. No desk book is registered on either
signal now; one may be registered later, before its first decision, on the desk books' clock, band and cost.

What to expect: user vaults are few and slow; the literature on copy-trading says followers chase, so a fade is as likely as a follow, and a
TIMING cell is likelier than a BOOK. HLP's inventory leans against recent taking; if taker flow carries information, HLP is on the wrong side
of it and a fade of `hlp_pos` would follow the flow, which the tape lab's flow signals may already hold. A pass here that only restates taker
flow is not new.

**Tried for the vault list.** `{"type": "vaultSummaries"}` on api.hyperliquid.xyz/info answers 200 with an empty list. `{"type":
"vaultDetails", "vaultAddress": ...}` works for one vault (name, leader, relationship with childAddresses, account value history, apr, up to 100
followers) but lists none. `stats-data.hyperliquid.xyz/Mainnet/vaults` returns every vault with TVL, closed flag and relationship, and is the
cohort source.

**Considered and rejected.** Follower counts: vaultDetails returns at most 100 followers, a list and not a count, and costs 58 more requests an
hour; TVL from account value is recorded instead. Builder-dex positions: a second request per vault, as the wallet book. HLP Strategy X (TVL
$100.8M in the list) shows $1,000 of main-dex account value and no positions; it is kept in the cohort and recorded as it reads, not chased on
other dexes. Weighting `vault_pos` by TVL: the largest vault would be the signal. Deposits and withdrawals per vault: not a position, and
derivable later from the recorded account values. A liquidation-distance tilt: the wallet book's liq_tilt failed coverage on 2 coins (section
43), and vaults carry little leverage too.

## 61. First live desk day audited (2026-11-12, faults and display only, nothing registered changes)

The 14 desk books took their first positions at 2026-11-12 00:21 UTC. Twelve hold 20 coins (twap_abort 12), each side summing to half the
capital, with the 7 bp opening cost charged. whale_fresh held nothing because ranked_chg needs the snapshot 24 hours before the 23:00 reading
and the wallet book began at 06:00 on 11-11; it starts by itself on 2026-11-13. fresh_fade is empty until 2026-12-04, as registered. A
simulated next-day decision on a copy of the journal scored all twelve, counted missing funding hours, closed a delisted held coin at its tape
close and refused on a missing wanted mid, all as registered.

Fixed: `desk_books.signals` read the live TWAP lifecycle store whatever states were passed (a test fault only; the live book reads the live
store either way). The forward desk table showed t figures on 2 days (a gbm_1 t IC of -107 from a near-zero spread); a t is now left blank
under 5 days or on a degenerate spread. Display only: cells, verdicts and stored figures are unchanged. Kronos now loads its cached weights
offline and goes to the hub only when the cache lacks them, and its log line is stamped when the forecast ends rather than when it starts.
The outcome book recorder is restarted by keepalive.ps1 from today.

## 62. TWAP lifecycle archive compacted (2026-11-12, operations only, nothing scored changes)

Section 51's recorder appended every polled wallet's full `twapHistory` response to one `raw.jsonl` and every validated event to one `events.jsonl`. Each read parsed both whole files. After 14.9 hours they held 145.0 MB and 96.3 MB and were growing about 390 MB a day. One fwd_desk tick spent 9.9 s on lifecycle reads, and a single raw parse peaked near 590 MB of memory. Projected linearly, day 28 reaches about 6.5 GB raw and 4.4 GB events, with about 8 minutes of reads per tick and tens of GB of memory per parse. Day 182 reaches about 42 GB and 28 GB, with reads longer than the 45-minute hourly task. That would have stopped collection long before the registered looks.

**New layout** (`state/twap_lifecycle/`):
- `raw/<poll>.jsonl.gz` holds one gzip file per poll, written whole: temporary file, fsync, read back and compared, then renamed. A response is stored in full unless it is byte-identical to that wallet's last stored response. In that case a stub records the wallet, the time it was seen, the response's SHA-256 and length, and the segment that holds the full copy.
- `events/<poll>.jsonl.gz` holds the events that poll added, written the same way.
- `polls.jsonl` is unchanged and append-only. New poll lines also name their two segments.
- `index.sqlite` is derived only and can be rebuilt from the segments. It holds each wallet's archived event keys (for dedup), each wallet's last stored response hash, and the terminal events since recorder start in their order of record. Each segment is indexed in one transaction after it is published. Readers take one read transaction on the index and then parse only segments not yet indexed (normally none). The writer indexes any such segment before its next poll, so a crash between publishing and indexing loses nothing and counts nothing twice.

**Provenance restated.** Every response a poll received is still archived with its wallet, its seen time and its exact bytes. A stub's response is recoverable by hash, and `twap_lifecycle.expand_raw` returns every response in order. Raw responses are now made durable once per poll rather than once per wallet. If a poll dies part-way, the responses already fetched are still published, but a hard process kill can lose them, along with that poll's events, which the old code also never wrote in that case. Line ends are no longer kept: the first 73 raw lines, 37,575 events and 5 polls were written with Windows line ends. The migrated events segment holds the original bytes verbatim. Migrated raw records carry a `crlf` flag, so the original file can be rebuilt byte for byte.

**Unchanged:** `twap_abort`, its availability rule (latest poll at most 2 hours old, at least one success, no failure), the parse and dedup rules, the 7 bp cost, t 3.9, days 28/56/112/182, the poll budget and pacing, and the lock. The signal predicate is applied verbatim to the indexed rows. The index only narrows rows by terminal status, event at or after recorder start, and event time. Dedup by key stays exact: every key begins with its wallet (checked on all 228,468 archived events), so a per-wallet key set is the same as the global one. Poll completion, and so `available_at`, is now timed after the raw segment is durable, a fraction of a second later than before.

**Migration** (2026-11-12 10:26 local, between hourly polls, under `poll.lock`, `twap_lifecycle.migrate_legacy`). The new layout was built in a staging folder, verified, and then swapped in. The originals moved, not deleted, to `state/twap_lifecycle_before_compact/`; their SHA-256 values are unchanged (`raw` d4271c44…, `events` 1aee54f1…). Checks against the pre-change module reading those originals, on a frozen copy of the migrated store:
- the 228,468 events are equal record for record;
- all 673 raw lines are rebuilt byte for byte (541 full, 132 identical stubs);
- availability and abandoned units are equal, bitwise and in order, at every 5 minutes from an hour before the recorder to 3 hours after the last poll: 232 readings, 192 nonzero, 37 coins;
- `signal()` is equal at every hourly close, valued and unvalued (38 readings);
- health and status are equal.

Mismatches: 0. The flat archive holds 20,239 duplicate event rows from the five overlapping polls of the first hour, before the lock existed. They are kept and counted exactly as before. None has a poll completion time and none is terminal after start, so none can enter the signal.

**Measured:**

| | before | after |
|---|---|---|
| raw | 145.0 MB | 8.9 MB |
| events | 96.3 MB | 7.7 MB |
| index | none | 3.7 MB |
| lifecycle reads per tick | 9.9 s | 0.035 s |
| one available/abandoned/health/status pass | 1.5–2.3 s per call | ≤ 0.04 s |

Projected at today's rates, the archive grows about 33 MB a day (gzip 12–16x, plus the index), about 0.9 GB by day 28 and about 6 GB by day 182. Disk still grows with the archive, but tick reads no longer do. A synthetic day-182 store (4,368 polls, 8,736 segments, 1.1 M indexed terminal rows) measured 0.29–0.37 s of reads per tick.

**Robustness:** unpublished `*.tmp` files are ignored. Readers reject a damaged segment, an index naming a missing segment, or an unmigrated flat archive as corrupt, which makes twap_abort unavailable instead of flat. A complete malformed line in `polls.jsonl` still blocks collection, and an unterminated tail is still backed up to `quarantine/` before it is cut. Regression tests cover each of these: signal identity, dedup and stubs, a crash while publishing, a crash before indexing, a poll that lands while a reader is mid-read, index rebuild, the lock during migration, a failed migration check that leaves the flat store in use, and memoised `polls.jsonl` reads that see appended data.

**Machine note:** during this work, valid files failed to parse three times, at random places, and parsed cleanly every time they were re-read. This is consistent with the suspected CPU fault. Each failure raised rather than being accepted, and the migration was verified again afterwards. The old code read about 700 MB per tick, so it was more exposed to such faults than the new code.

## 63. The hourly tick: kept-alive reads, locked outcome files, a deadline (2026-11-12, operations only, nothing scored changes)

A profile of 48 hours of ticks found a normal fund tick takes about 15 minutes (about 31 when the shadow books are due), almost all of it
waiting on paced reads. Public reads now reuse one connection per thread (apex/http_keepalive.py: same request, no cookies, a stale socket
re-sent once, a timeout never re-sent), proven equal on the same answers; the order path is untouched. The wallet book's hourly signals are
derived once per snapshot and kept, proven equal to the full recompute on the real record. The outcome recorder and the hourly tick rewrote
the same day files without a lock: three writers at once corrupted a day file in a test of the old code, so every shared write in
hl_outcomes now holds an OS byte-range lock, and the processes were restarted on it at 02:20 UTC. fund_tick now gives its subprocess steps
what remains of a 42-minute deadline and kills a late child with its tree, sparing the detached Kronos forecast; the ledger keeps its own
allowance, and its input blobs and anchors are written whole and then renamed, so a killed ledger step cannot leave a half file behind.
Disk: about 1 GB a day in all with 137 GB free, so storage needs a decision within about three months.

## 64. xyz opening-range breakout, registered forward from 2026-11-13 (2026-11-12)

Source: the public day-trader-skill pack (Jakeschincariol/day-trader-skill, MIT), read as text and not run. Its trader-scanner, trader-entry,
trader-exit and trader-timemachine skills describe an opening-range breakout on US cash equities. Hyperliquid's xyz builder dex trades US
equity and index perps around the clock, so the 09:30 New York open is a real event there, and APEX had not tested the rule on it (the
gold Asia-session breakout of the master plan and the Throne breakout are different rules on different markets).

The rule is the pack's defaults, unchanged: a 15-minute range from the 09:30, 09:35 and 09:40 five-minute bars; entry at the close of the
first later completed bar closing outside the range; stop at the range midpoint, target 1R, flat at 15:55 (12:55 on early closes), last
entry 15:30; a same-bar stop and target counts as the stop. Long and short are separate cells. Universe, eligibility, cost (xyz taker fee
and the hl_xyz slippage tiers), the NYSE calendar for 2026 and 2027 and storage are in `apex/xyz_orb.py` and docs/XYZ_ORB.md. Scored from
2026-11-13; earlier sessions are diagnostic only. Looks at 28, 56, 112 and 182 scored sessions (2026-12-23, 2027-02-04, 2027-04-27,
2027-08-06 with none missed) at t 3.9 with both halves positive. Reads: 2 cells x 4 looks = 8, the running total from 1,256 to 1,264.

Provenance, stated plainly: the module was begun by a Claude agent that stopped at a usage limit while fetching history, and finished by
an OpenAI Codex pass; neither record proves that no historical outcome was seen before the constants were fixed. The constants are the
pack's published defaults, chosen before any APEX run, so nothing was tuned; any historical replay is a reality check and never evidence.
Considered and rejected from the pack: the Congress trade tracker, SEC news and earnings readers, the Yahoo stock scanner and the Alpaca
broker, all US cash equity outside the venues. The pack's pre-trade checklist became the order gate of section 65.

## 65. Order gate, testnet tracking, recovery bundle and tape compaction tool (2026-11-12, operations; Codex pass reviewed)

- `apex/live/order_gate.py`, used by every runner through the Executioner: it can only remove planned orders. Caps of 200 orders a cycle and
  1,200 a UTC day, 40 % of equity in one order on any coin but the hedge, and new risk stopped once the day's loss reaches half the runner's
  day-loss limit; on any fault only reductions go. Thresholds were set with headroom over the busiest real cycles (72 orders in one paper
  cycle, 392 testnet orders on 2026-11-11, 14.8 % of equity in one order). Each order gets a plain-words line in tickets.log. Opening orders
  whose limit would sit more than 100 bp from the mid are refused, and the testnet venue accepts only the exact testnet API origin.
- Testnet tracking (docs/TESTNET_TRACKING.md): orders under the venue minimum after rounding are recorded as skipped, ownership checks
  persist the fill ids already accounted so a restart cannot replay a fill twice, and the gap report handles short windows.
- `apex/recovery.py`: a checksummed local backup bundle of code and research state (not raw tape or keys), restored and verified in a drill.
  `apex/runtime_release.py` fingerprints the code a long-running loop started with; `apex/ops_audit.py` reports what is running.
- `apex/compact.py`: a dry-run-by-default recompressor for closed tape days; nothing has been applied (docs/TAPE_COMPACTION.md).

Nothing registered, scored or sized changes. Full suite 1,649 passed on the reviewed tree.

## 66. Closed-day compaction applied; the recorder now shares the compactor's lock (2026-11-12, operations only, nothing scored changes)

Recorded data grows about 1 GB a day against about 121-137 GB free. `apex.compact` had never been applied. Its own note said applying needed quiescent closed days because the recorder did not share its lock.

**Closed days are not quiet.** `hl_recorder.Tape.add` files each row by its own feed timestamp, not by the wall clock. Each reconnect replays every coin's recent trades, so a thin coin's last trade lands in an old hour. The file times on disk show it: trade hours were appended up to 24.9 hours after they closed (`trades/2026-11-07/11.csv.gz`), and in older hours of the xyz store too. bbo and book rows carry the feed's current time, and ctx rows the wall clock, so in practice those kinds only reach the current hour. For trades, no code bound limits how old a replayed trade can be: a coin silent for days would reopen a day that old. No proof of quiet was possible, so the recorder and the compactor now share a lock:

- `apex.compact.writer_lock(root)` is the operating-system lock on the first byte of `<root>/.tape.lock`. The operating system releases it with the handle, so nothing stale is left to clear.
- `Tape.flush` takes it without waiting for any append to a closed UTC day. If the lock is held, those rows stay buffered for the next 15-second flush. Appends to the current day never take it.
- The compactor holds the lock for each file's publication. A recorder still running the old code takes no lock, so publication does not depend on it. The original is hard-linked into the backup folder before the atomic replace. Its size is checked again afterwards, and any whole gzip members appended in that window are carried over to the new file. The live file must then decompress to a prefix equal to the original's full content. Windows also refuses to replace a file that a writer or reader has open. Each file is also checked for size and mtime before recompression, after it, and again under the lock.

The outcome trade feed (`hl_outcomes._stream`) names its file from the wall-clock UTC date at the moment it writes, so it only ever writes today's file. Closed outcome days are provably quiet. Their last writes on disk are all at 23:59 UTC.

**Formats.**
- Tape (`data/hl/tape`, and the dead `data/hl/xyz/tape` store whose last write was 2026-11-09 06:48 UTC): gzip CSV at the same path. A dozen modules read `<kind>/<day>/<HH>.csv.gz` directly with `pandas.read_csv` or `gzip.open`, so the path and container stay. The recorder's per-flush gzip members are rejoined into one level-9 stream. A file is rewritten only if it saves at least 5 %.
- Outcome trades (`data/hl/outcomes/trades`): `<day>.jsonl` becomes `<day>.jsonl.xz` (xz preset 6), byte for byte, CRLF line ends included. `hl_outcomes.load_trades` reads either layout through `trade_files()`, one file a day in day order. While both exist mid-compaction it reads the `.jsonl`, so no day is counted twice. Duplicate lines are kept: `load_trades(unique=False)` still sees them, and xz already removes the redundancy.

**Measured on every closed day (dry run, all files recompressed for real):**

| store | closed bytes | after | ratio |
|---|---:|---:|---:|
| tape bbo | 443.3 MB | 399.8 MB | 0.902 |
| tape book | 1,908.9 MB | 1,905.6 MB | 0.998 |
| tape ctx | 44.7 MB | 33.4 MB | 0.748 |
| tape trades | 987.7 MB | 934.1 MB | 0.946 |
| xyz tape (all kinds) | 536.1 MB | 503.6 MB | 0.939 |
| outcome trades | 953.3 MB | 34.3 MB | 0.036 |

Gzip recompression of the tape is worth about 3 %. Outcome trades are worth 96 %. Parquet with zstd measured 0.49 to 0.60 of the gzip size for trades and book hours. That would be the next real lever, about 1.5 GB of the 3.9 GB tape, but it needs every tape reader changed and is not done.

**Applied** to closed days older than 2 days (through 2026-11-09). Originals were moved to `data/hl/_before_compact/{tape,xyz_tape,outcomes_trades}` on the same drive and nothing was deleted. Outcome trades: 3 days, 536,232,806 bytes now in the backup, 19,431,060 bytes of xz live. Main tape: 322 hour files rewritten and 146 (all book, and some others) left as they were, below the 5 % threshold, saving 66,439,697 bytes, with 620,498,318 bytes of originals in the backup. xyz tape: 212 rewritten and 77 left, saving 29,390,247 bytes, with 181,930,320 bytes of originals in the backup. No errors. No late appends occurred during the run. Deleting the backup folder frees 1,338,661,444 bytes in all. An independent pass found every one of the 537 originals equal to its live file's content. Reader outputs were compared before and after, as digests of `load_trades` in both modes and `maker_score` on all five closed outcome days, and of `read_tape`, `tape_lab._read`, `exec_meter.Mids`, `hl_capacity._read`, `maker_exec.Tape.market`, `ops_audit.tape_audit` and plain `read_csv` on every hour of 2026-11-06 and 2026-11-09. Every one was identical.

**Running.**
```
python -m apex.compact --root data/hl/tape                                    # dry run; trial copies go to the system temp folder
python -m apex.compact --root data/hl/tape --apply --min-age-days 2 --backup data/hl/_before_compact/tape --summary
python -m apex.compact --root data/hl/outcomes/trades --format jsonl --apply --min-age-days 2 --backup data/hl/_before_compact/outcomes_trades --summary
```
`--apply` refuses to run without `--backup`. The backup must lie outside `--root`. Rerunning skips files that are already compact. Deleting `data/hl/_before_compact` is the owner's step, and it frees the bytes listed above.

**Restart note.** Processes started before this change keep the old code. The old recorder is covered by the carry-over above. The old `hl_outcomes record` loop reads only `*.jsonl`, so until it is restarted its 10-minute summary scores makers on 2026-11-10 onward only. The hourly `hl_tick` step imports fresh code and scores all days. The ledger does not read that summary.

## 67. The testnet copy tracks its own targets: reductions raised to the minimum, skips reported, a trigger floor, marks recorded (2026-11-12, operations only, nothing scored changes)

Why. The testnet copy of stack_max ran -0.90 % behind its paper book over the same 73 hours (2026-11-09 05:00 to 11-12 06:00). About -0.71 % of that was tracking, mostly from the $1,000 account's $10 minimum order (the read-only diagnosis of 2026-11-12). No target, strategy rule, size rule or cost model of any paper runner changes here, and the paper plans are byte-identical (below). Funding the copy at $10,000 of testnet USDC (that diagnosis's F1) is the owner's call and is not done.

What changed (testnet copy only):
- **Reductions raised to the minimum (F2).** The Executioner now asks a venue that has a minimum (`venue_order`; only `StackTestnetVenue` has one) about each planned order before the order gate sees it. A reduce-only order on a real testnet leg whose gap is at least half the minimum ($5) and under $10 is sent at the smallest size that clears $10 after the venue's size rounding and the sell's 0.5 % limit. It is never larger than the position: past that it becomes the whole close, which the venue takes below its minimum. The reduce-only flag stays. Gaps under $5 stay skipped. Opening orders under the minimum stay skipped and are never enlarged. The Executioner keeps the planned order if a venue's answer would grow an opening order, push a reduction past the position, or change anything but a reduction's size. The gate then passes or blocks the raised order on its own rules.
- **Skips reported as skips (F3).** A venue skip is no longer `Fill(ok=True, 0)`. Skipped before the gate, it goes to the journal's `skipped` as "skipped: under venue minimum $10 (...)", and the gate's tickets get a `SKIP` line. The order is never counted as sent. Skipped only at submit, it is a not-ok Fill with that reason, and `OrderGate.release` gives its count back. `failed` leaves skips out. The Executioner counts them apart as `venue_skipped`, and the journal's `gate` block carries `venue_skipped` and `venue_adjusted`. `testnet_skipped.jsonl` keeps its lines and adds `reduce_only`. The fast watch and the limit passes read `failed`, so they do not alarm on skips.
- **Trigger floor (F8).** `sleeves_moved` ignores a change smaller than the venue's minimum over equity ($10 / about $980 ≈ 1.02 %). `applied_extras` also counts a coin as applied when it was skipped only for the minimum (by the planner or the venue), because the venue cannot trade that gap. Both apply only to a venue with `min_order_usd`. On 2026-11-12 06:20 all 11 coins that kept "sleeves" firing were planner skips "below venue minimum 10". Their raw sleeve drift was $10 to $60, but after the net caps (crypto 0.60, xyz 0.39) and netting with the carry, their orders came to under $10. That is why all 78 testnet cycles fired on `sleeves`.
- **Spot USDC at start (F9).** With the HYPE hedge on the paper shadow, `open_venue` reads the testnet's public `spotClearinghouseState`. If more than max($10, 1 % of perp equity) of USDC sits in the spot wallet, the copy does not start that hour (`fallback_paper`, with a "move it to the perp wallet" reason; not a REFUSED hold). It starts at the next pass once the USDC is moved. When the hedge trades on testnet spot, this check is skipped.
- **Marks in the journal.** After each testnet cycle the journal line it wrote gets a `marks` field: `{"t", "testnet": {coin: mark}, "mainnet": {coin: mid}, "kind": {...}}`. Testnet marks are each real leg's positionValue / size, from the clearinghouse read the copy already makes (the testnet mid where that has none). Mainnet mids are the cycle's own, for every held coin. There are no new calls. The field is added in place, only to the last line, only when its cycle and time match. The line's bytes and CRLF ending are kept.

Proof that paper is unchanged: HEAD's `execution.py` and `order_gate.py` were run against the working tree's on every recorded paper cycle: 53 cycles across stack, stack_c, stack_n, stack_max, stack_lab and paper, 1,146 orders, with inputs rebuilt from each journal. The result, the paper venue's state file, tickets.log and order_gate.json were byte-identical in 53 of 53 cycles. On 1,500 random cycles ($1k to $100k equity, small and large gaps) they were byte-identical in 1,500 of 1,500. `sleeves_moved` and `applied_extras` with paper's arguments (no floor, no `under_min`) matched HEAD in 40,000 of 40,000 random cases. Paper venues have no `venue_order` and no `min_order_usd`, and their Executioner result has no new keys.

Replay of the recorded testnet cycles (81 journal cycles, offline, positions rebuilt from testnet_fills.jsonl, a stand-in exchange at 6-decimal sizes):
- 794 stuck partial reductions: 632 skipped under $10, plus 162 sent and refused by the venue for its minimum.
- 573 of them (72 %) would now go. 513 would be raised to $10.00-$10.07, and 60 would be the whole position ($7.72 and up).
- 221 would stay skipped (gaps under $5).
- 73 cycles had a stuck reduction.
- No opening order grew. The 5 opening skips stay unenlarged, and all 164 orders that went out before go out unchanged. Two INIT reductions show as raised only because the rebuilt position differs from what the venue reported then.
- This replay is static. Once a reduction goes, the next hour's repeat is gone, so the real count of orders is much lower than 573.

Not changed: the planner's $10 minimum on shadow legs (paper venues have none, but the planner applies it to all), the 0.3 % band, MAX_ORDERS_DAY (calibrated on a day whose 392 orders included about 16 skips an hour; it can only be looser now, so it stays until the owner looks), and the paper runners.

Files: apex/desk/execution.py, apex/live/order_gate.py, apex/live/stack_testnet.py, apex/live/stack_exec.py; tests/test_testnet_min_order.py (new), tests/test_stack_exec.py, tests/test_testnet_tracking.py.

Measurement (same day): testnet_gap now prices every fill at its own minute, prices paper over the identical span with its costs and
funding, reads the account's public funding as its own line and closes the split by construction. Over 2026-11-09 05:05 to 2026-11-12
06:20 UTC: testnet copy -1.81 %, paper over the same hours -1.12 %, gap -0.69 % (testnet prices -0.40, tracking -0.78, testnet funding
+0.46, fees and slippage -0.12, paper costs -0.03, rest +0.18). The scoreboard shows that same-span row and flags runner equity older than
2 hours as stale. The headline -1.89 % against +0.22 % compared different spans.

## 68. A duplicate ledger line, removed within the hour; the ledger now has one writer (2026-11-13, operations, nothing scored changes)

At 01:07 UTC Claude ran `python -m apex.fund.ledger` by hand, taking it for the read-only board, while the hourly tick's
ledger step ran. Both appended seq 114 on line 113: the hand-made one at 01:07:04Z, the tick's at 01:07:16Z. Anchor files
are named by seq, so the tick's (written last) replaced the first's: the outside time-stamps cover the tick's line only. The
offline check failed (line 115 numbered 114, and recomputation off the doubled line).

Repair, 01:20 UTC: the hand-made line was removed, so the chain reads 113, then the tick's 114, as if the manual run had not
happened. It is kept byte for byte with its hash in `state/ledger_removed/` together with the whole file as it was. Its
figures differed by cents (full_stack_b 9,906.41 against 9,906.95, from prices 12 s apart). The offline check passes again:
115 lines, all covered by in-time stamps. Whoever audits the record should know that one appended line was removed, and why.

Fix: `ledger.run` takes an OS lock (`state/ledger/.writer.lock`), so a second writer waits and then finds the hour done. The
bare `python -m apex.fund.ledger` now prints usage and writes nothing; writing by hand needs `write`.

## 69. stack_max_1k: stack_max concentrated onto the legs a $1,000 account can hold (registered 2026-11-13, operations, forward only)

Why. The testnet copy of stack_max trades a $1,000 testnet account. Many of stack_max's legs are under Hyperliquid's $10 minimum order at
that size, so the copy cannot hold its targets: over 2026-11-09 05:05 to 11-12 06:20 UTC tracking was -0.78 % of a -0.69 % gap
(section 67). On the 2026-11-13 targets stack_max holds 85 perp legs besides HYPE, 24 of them under $10 at $1,000 equity. The owner asked for a
version sized for $1,000. Its purpose is operations: to measure execution on a book the $1,000 account can actually hold. It is not a new
strategy, it scores nothing, and no scored book or registered parameter of stack_max changes.

Rule (fixed before anything was run on it, and not to be tuned on results). `stack_exec.concentrate(sleeve_targets, equity, min_usd=10,
keep_usd=20)`, a pure function: within each sleeve separately, keep the largest legs by |weight| and drop the smallest one at a time until
every kept leg, after the sleeve's gross is rescaled onto the kept legs, is at least keep_usd at `equity`. The sleeve's gross, each kept leg's
sign and the kept legs' relative sizes are unchanged. A sleeve that cannot keep one leg at keep_usd is dropped. Ties break by coin name.
The hedge coin (HYPE) is not counted and passes through as it is; zero weights are left out.
- Sleeves: the carry (stack_n's netted carry and unlocks, judged at the twice-the-file weight the stack gives it), trend, ML, macro and
  bayes_band, each on its own; the weekend fade once, at entry, after its stress sizing, and then held to the exit as before.
- Everything after is stack_max's: the HYPE hedge, the funding stop (a stopped leg goes to 0, not redistributed), the net caps, the margin fit
  and its cut order, the limits, the emergency exits, the order gate. The gate's caps stay (40 % of equity in one order); on the 2026-11-13
  targets the largest concentrated leg was 9 % of equity. A sleeve concentrated onto one or two legs could pass 40 %; the gate blocks that order.
- keep_usd is twice the minimum so that the net caps (about 0.55-0.64 crypto and 0.39 xyz lately) and the margin fit can cut a leg without
  taking it under $10. Legs can still land under $10 where two sleeves net against each other on one coin.

Two places, one function:
- Paper twin `stack_max_1k` (state/hl_core_exec/stack_max_1k): rule equity fixed at $1,000. The concentration is worked out as if equity were
  $1,000, then the weights apply to the paper runner's own equity ($10,000 paper). It runs in both hourly ticks after its own limit pass,
  in the fast watch, hl_status and the scoreboard, like the other stack runners.
- The testnet copy, when APEX_STACK_TESTNET=stack_max_1k: concentrated at the testnet book's own equity each cycle. Its state is
  state/hl_core_exec/stack_max_1k/testnet, beside its twin, so `python -m apex.live.testnet_gap --runner stack_max_1k` compares the copy with
  the twin and the gap measures execution on the same book. (The copy's equity is about $980, so at the margin its kept legs can differ from
  the twin's fixed $1,000 by a leg or two.)
- Switching runners: the account still holds stack_max's book. The new runner's testnet folder takes over the last runner's ownership snapshot
  once (owned.json, risk, funding stop, no-book list, fade legs, gate counts and the paper shadow), the old snapshot is renamed
  owned.handed_over.json and its status says where it went, and check_owned verifies the account as on any start. Two claimants refuse.

On the 2026-11-13 01:30 UTC targets at $1,000: carry keeps 37 of 66 legs, trend 11 of 48, ML 24 of 32, macro 12 of 13, bayes_band 2 of 20.
After netting, the net caps and the margin fit, the book handed to the cycle holds 57 perp legs besides HYPE (stack_max: 85), 5 of them under
$10 at $1,000 (stack_max: 24).

Proof that stack_max is unchanged: HEAD's stack_exec.run against the working tree's, the whole runner, compared byte for byte after every pass
(the record and every state file: journal, tickets, gate, venue, spot, risk, last_run, fade legs, funding stop): 44 of 44 hourly and limit
passes on the real stack_max paper state and the real target files, 28 of 28 passes through a synthetic weekend fade (entry, hold, emergency,
exit), and max_extras identical in 400 of 400 random sleeve files. stack_max's runner arguments carry no concentration.

Verdicts. This is an execution measurement, not a test of an edge. The gap between the copy and its twin is read only at days 28, 56, 112 and
182 after the switch, with no change to the rule in between. No running figure is evidence.

Switch: `state/testnet/runner.txt` names the runner the copy follows (keepalive reads it over run.ps1's line, so the key's file is not edited).

Files: apex/live/stack_exec.py, apex/live/stack_testnet.py, apex/live/testnet_gap.py, apex/hl_status.py, apex/hl_scoreboard.py,
apex/daily_report.py, scripts/hl_tick.py, scripts/fund_tick.py, scripts/keepalive.ps1; tests/test_stack_max_1k.py (new).

## 70. Outcome markets, the taker side: `outcome_taker`, registered forward from 2026-11-13 03:00 UTC (registered 2026-11-13, before any value of it was read)

Why: the status line has shown "Makers -0.0082 a dollar on 786,643 settled trades" (cluster 139, section 17's maker score): in these
books the resting side lost to settlement on average, so takers gained before fees. That figure was seen before this design, so it
motivates the rule and is not evidence for it. Only positions opened from 2026-11-13 03:00 UTC are written or scored, ever; no past hour
is replayed, and no figure of this rule on past data was computed.

The rule, fixed here and not to be tuned:

- Every whole UTC hour H, each outcome market that is listed, unexpired and not settled. Each outcome id is its own Yes/No book (Yes coin
  `#<id>0`, No coin `#<id>1`, one book), so a question with more than two outcomes gives one market per outcome.
- Signal: at least 20 recorded taker trades in [H - 1 h, H), each print once by trade id. Net = taker-buy notional less taker-sell notional
  of the Yes side, with every print stated as Yes as `hl_outcomes.trade_row` and the maker score already state it (a print on the No coin
  at p is a Yes print at 1 - p with the taker's side turned; notional is Yes price times size).
- If |net| >= $500, buy $100 of the side takers net bought: Yes at the recorded best ask, No at 1 less the best bid (the one-book model
  of `hl_outcomes.touch`), from the first recorded snapshot of that outcome at or after H and no more than 15 minutes after it. No position
  if that book is missing, older than 15 minutes, or empty on either side (both sides are needed to price the control).
- Fee: `hl_outcomes` has no fee model (the venue charges zero "during initial testing"), so 0 is charged, and each row keeps its fee field
  so a fee can be applied on re-scoring if the venue starts charging.
- Held to settlement; 1 a share for the winning side. One position per outcome per hour; no cap on concurrent positions; $100 each.
- Control: a random side, seeded by (outcome, hour) through SHA-256, the same $100 at the same book's price for that side.

Settlement is the maker score's own reading of the books (`hl_outcomes.results`): an outcome gone from the latest snapshot whose last mid
was 0.9 or above (Yes) or 0.1 or below (No). One guard is added: it must have been gone for at least an hour, so a book that one snapshot
failed to fetch is not read as settled. An outcome that vanishes between 0.1 and 0.9 stays unsettled and is not scored. This is a stand-in
for the venue's settlement record, as it is for the maker score.

Score: per dollar staked (payout / stake - 1 per position) and the total in dollars, the control the same way. Looks at days 28, 56, 112 and
182 from the start (2026-12-11, 2027-01-08, 2027-03-05, 2027-05-14, 03:00 UTC), each on the positions opened before that date and settled
by it. **CANDIDATE at a look with t >= 3.9 against zero on per-position returns, a positive mean, and the control's mean at or below zero;
FAILED at day 182 otherwise.** Positions in the same hour and market are correlated, so t is optimistic; the bar is not lowered for it.
Nothing but counts (positions opened, settled, open, hours decided) is shown before a look. Reads: 1 cell x 4 looks = 4, the running total
from 1,264 (section 64) to 1,268, unless sections in between have added reads.

Size, read before the start and as a count only: over the twelve closed hours 2026-11-12 13:00 to 2026-11-13 00:00 UTC, 42 to 122 markets an
hour had 20 or more taker trades, and 10 to 27 had |net| of $500 or more, of which 10 to 26 had a usable book. About 20 positions an hour,
nearly 500 a day. No price, side or return was read.

Code: `apex/outcome_taker.py` (`record`, `settle`, `status_line`, `verdict`), run by the hourly tick as its own step right after
`hl_outcomes`. It reads only what hl_outcomes records, the snapshots under its writer lock and the trade feed; no venue reads, no orders, no
keys. An hour is decided once its book window has shut (30 minutes after H). State: `state/outcome_taker/{positions,hours,settlements}.jsonl`,
each position with every input needed to re-score it (counts, buy and sell notional, the book's time, bid, ask and sizes, side, price, fee,
shares, and the control's side, price and shares). Tests: `tests/test_outcome_taker.py`, offline fixtures only.

Start, recorded 2026-11-13 06:10 UTC. The step was added to `scripts/hl_tick.py` (the server's tick) but not to `scripts/fund_tick.py`, which
is the tick this PC runs, so the 03:00, 04:00 and 05:00 hours were not decided on time. They were decided at 06:10 UTC by one hand run of
the same `record()` and `settle()`: the rule reads only what hl_outcomes had already recorded for each hour, so deciding later changes
nothing it reads; no return, price or side tally was looked at (the run prints counts: 3 hours, 53 positions, 2 outcomes settled).
fund_tick now runs the step after hl_outcomes; a test fails if any hl_tick step is missing from fund_tick; and hl_status shows the
outcome_taker line, with an alert, whenever the outcome feed exists, so a tick without the step can no longer stay silent.

## 71. The testnet account follows `stack` (full_stack's runner) from 2026-11-13 (registered 2026-11-13 before the switch, operations, nothing scored changes)

Why. The owner asked for the best book on the one testnet account. Of the stack runners, `stack` is the one whose design passed an untouched
holdout (full_stack, 65.5 % a year over 10 months, section 10); the others add parts chosen after seeing dates (stack_max, cluster 138) or
parts that failed or were not tested out of sample. It also fits the account as it is: on the 2026-11-13 targets at $985 equity its carry
holds 31 legs, none under Hyperliquid's $10 minimum (smallest $11.05; stack_c has 17 under $10, stack_n's and stack_max's carry 17), so the
copy can hold the registered book with no concentration and no new rule: the concentration of section 69 is not applied to it. Its paper
runner's record so far (+2.23 % over 6.2 days, drawdown 0.31 %) is not the reason and is no evidence: section 5's rule still decides at
the checkpoints, and the switch is not reversed or repeated on any running figure.

What changes. state/testnet/runner.txt says `stack`; keepalive restarts the testnet loop and the fast watch with it. The new folder
state/hl_core_exec/stack/testnet takes over stack_max_1k's ownership snapshot once (section 69's handover), and stack_max_1k's copy ends
there ("handed_over"). The account then trades to full_stack's targets: carry, the HYPE hedge and the weekend fade at the runner's stress-tested
size, at the account's own equity, with every limit, the order gate and the emergency exits unchanged. Builder (xyz) legs have no testnet
market and stay in the paper shadow as before. stack_max_1k keeps running on paper as a book. The copy is compared with its own paper runner
(`python -m apex.live.testnet_gap --runner stack`); that gap is read only at days 28, 56, 112 and 182 after the switch.
## 72. Cross-asset spreads on builder markets: `xa_pairs` and `xa_pairs_gated` (clusters 254 and 255, registered 2026-11-16 before any spread, z-score or return of these pairs was computed)

Asked for by the owner: statistical arbitrage across Hyperliquid, cross asset, with creative pairings. What the estate already holds and how this differs: cluster 245 (`pairs_arb`) picked cointegrated crypto pairs by data and failed; cluster 76 (`pca_statarb`) traded residuals of all coins and made 1.21 before cost, 0.30 after; `twin_gap`, `lever_gap` and `dex_gap` trade one asset listed twice or a fixed multiple, beat their random controls and lost to cost; `proxy_gap` (110) traded crypto stocks against BTC and failed. Here the pairs are chosen by economic tie alone, before any data was read, across commodities, indices, currencies and sector peers on the builder dexes, plus one index against a basket of its largest members. The second book adds the lesson of every test above: it trades only when the expected reversion pays three times its own round trip and the position is not paying funding while it waits.

**Spreads, fixed now (15):**
- Commodities: `xyz:GOLD`~`xyz:SILVER`, `xyz:PLATINUM`~`xyz:PALLADIUM`, `xyz:CL`~`xyz:BRENTOIL`, `xyz:PLATINUM`~`xyz:GOLD`
- Indices: `xyz:SP500`~`xyz:XYZ100`; `xyz:XYZ100`~ an equal-weight basket of `xyz:NVDA`, `xyz:AAPL`, `xyz:MSFT`, `xyz:AMZN`, `xyz:GOOGL`, `xyz:META`, `xyz:TSLA` (the basket's log price is the mean of its members' log prices, each from its first bar; it is traded as equal weights across the members)
- Currencies: `xyz:EUR`~`xyz:GBP`, `xyz:EUR`~`xyz:JPY`
- Sector peers: `xyz:NVDA`~`xyz:AMD`, `xyz:MU`~`xyz:SNDK`, `xyz:AAPL`~`xyz:MSFT`, `xyz:GOOGL`~`xyz:META`, `xyz:COIN`~`xyz:HOOD`, `xyz:MSTR`~`xyz:COIN`, `xyz:TSM`~`xyz:NVDA`

**Rule (`xa_pairs`, cluster 254):** 4-hour bars. Hedge: rolling OLS of log a on log b (with intercept) over the last 180 bars (30 days), at least 120, using bars up to and including the decision bar; beta held to 0.2..5. z is the decision bar's residual over the window's residual standard deviation. Enter when |z| >= 2 and <= 4: long a and short b when z < 0, the reverse when z > 0. Leave when z reaches 0 or crosses it, after 30 bars (5 days), when |z| > 4.5, or when a price is missing. Decided on one bar's close, filled at the next (delay 1). At most 5 spreads open, the largest |z| first; each gets gross 2 / (5 x 1.5) of capital, split between the legs as 1 : beta. Both legs need $100k a day trailing 30-day median volume. Costs: each leg pays its market's taker fee (growth mode as today) and the rank-based slippage of `hl_xyz.slip_bp`, on entry and on exit. Funding charged on both legs every bar.

**Rule (`xa_pairs_gated`, cluster 255):** the same, entering only when (a) |z| times the residual standard deviation is at least 3 times the round trip of both legs (fee plus slippage, in and out), and (b) the position's trailing 7-day funding, long leg's received less short leg's paid, is not negative.

**Dates and bar (as section 11):** development to 2026-06-30, holdout 2026-07-01 to 2026-11-15. A book passes development with Sharpe >= 0.75, positive a further bar late and at double cost, and above the mean of 30 random-side controls (same entries and exits, side drawn at random). Only a book that passes development has its holdout read; it then needs Sharpe >= 0.5 there. DSR is reported at the firm trial count, which goes to 247. Code: `apex/statarb.py`.

**Forward run, whatever the backtest shows:** both books are scored forward on paper from 2026-11-16 by `apex/fund/statarb_shadow.py` in the hourly tick, no capital and no orders, like the builder books in section 11. Verdict at 12 weeks: FAILED at any time on a 10 % drawdown; CANDIDATE at 12 weeks with a net gain and Sharpe above 0.5, otherwise FAILED.

Known gaps, stated now: builder markets started trading between October 2025 and May 2026, so several spreads have short or no development history and the holdout carries more of the evidence; delisted markets have no history (survivorship, as in every builder test); growth-mode fees are today's status applied to all dates; GBP and PALLADIUM may sit under the volume floor and trade little or never.
### Clusters 254 and 255 results (recorded 2026-11-16)

Development, 2025-10 to 2026-06-30 (about 200 scored days; builder markets start at different dates):

| Book | Sharpe | Before cost | A bar late | Double cost | Random-side control mean / 95th | Total | Max DD | DSR at 247 | Result |
|---|---|---|---|---|---|---|---|---|---|
| `xa_pairs` | -1.99 | -1.37 | -1.94 | -2.61 | -0.48 / 1.14 | -12.1 % | 14.3 % | 0.00 | fails development, holdout stays locked |
| `xa_pairs_gated` | -0.47 | -0.11 | -0.38 | -0.83 | -0.09 / 2.22 | -3.2 % | 9.6 % | 0.01 | fails development, holdout stays locked |

Both fail before cost, so this is not a cost problem as in clusters 70, 71 and 76: over five days on 4-hour bars these spreads kept going more often than they came back, and the plain book sits well under its random-side control. The gate halved the trades and most of the loss, which is what it is for, and still had nothing to keep. Single spreads differ (development Sharpe from -3.2 to 2.9, with `nvda_amd`, `mstr_coin` and `sp500_xyz100` above 1.5), but fifteen spreads on about 200 days will show some like that by chance, so none is picked out, and the opposite rule (spread momentum) is not tried on these dates: `hl_resid_mom` (cluster 99) already found residual momentum here and failed its holdout. Engine checks in `tests/test_statarb.py`: it earns on a synthetic spread that truly reverts, its random control does not, costs and funding only take away, and no decision reads a later bar.

One fault found while checking and fixed before this was recorded: a position closed when z reached the side it held, so a random-side control trade on the wrong side closed a bar later while a right-side one was held to reversion, and the control looked nearly as good as the rule. Positions now close when the spread is back, whatever side was taken. `twin_gap` (cluster 70) closes the same way (`np.sign(g) == side`), so its random-side control was mostly one-bar round trips; its own result does not change.

Both books run forward on paper from 2026-11-16 as registered (`apex/fund/statarb_shadow.py`), verdict at 12 weeks. Firm-wide trial count goes to 247.
## 73. `stack_all`: every running book that has held up, in one stack on the testnet account (registered 2026-11-16, operations, forward only)

The owner, 2026-11-16: "all of the best strategies that work and run should be in their own stack running on the testnet account". `stack_all` is `stack_max`'s runner unchanged (carry and unlocks netted, the HYPE hedge, the weekend fade, trend, ML, macro and `bayes_band` at 0.12, the same targets, limits, margin target 0.80, net caps and cut order) plus the two rules that passed cluster 235, `chassis_robot_breakout` and `chassis_refined_gold`, each at 0.12 of equity across the 20 lab coins (`estate_shadow.CHASSIS_STACK_WEIGHT`, the share cluster 234 gave `bayes_band`). They give way first in the margin fit, as `stack_max`'s added sleeves do. Not in it: the lab five (failed 2026, cluster 227), `superatr_*` (gold-only or failed fresh coins), the stat-arb books of section 72 (failed development) and anything still under its first verdict date on its own.

It has its own paper record in `state/hl_core_exec/stack_all` from its first pass, and `stack_max`'s record is left as it is. The testnet copy is switched to it by `state/testnet/runner.txt`, with a restart, through the existing handover (section 71): the owner's instruction is the approval for that switch. One week of forward data says almost nothing about any of these parts; the testnet run measures fills and costs on the combined book, it does not prove the parts.
## 74. Gated same-asset gaps: `twin_gated` and `lever_gated` (clusters 256 and 257, registered 2026-11-16 before either was run)

The owner asked to keep building statistical arbitrage until something holds, in better places. The one place on this venue where spreads were seen to close is where they must: one asset listed twice (`twin_gap`, cluster 70) and a leveraged ETF against its index (`lever_gap`, 71). Both beat random sides and lost to cost. Section 72's gate (trade only when the move pays three round trips and the position is not paying funding over the last week) goes onto exactly those rules, nothing else changed:

- `twin_gated`: `twin_gap`'s pairs, gap, 1 % entry, exits, five pairs, sizes, volume floor, doubled slippage and funding, entering only when |gap| is at least 3 times the pair's round trip (both legs, in and out, at that doubled slippage) and the position's trailing 7-day funding is not negative. A position leaves when the gap returns or flips relative to its entry, whichever side was taken (the control fault found in section 72).
- `lever_gated`: `lever_gap`'s three pairs, 24-hour drift, 1.5 % entry and 24-hour hold, sizes and costs, entering only when the drift times the ETF leg's weight is at least 3 times the pair's round trip and the trailing 7-day funding of the position is not negative.

These dates have been read for the ungated rules, so this is weaker evidence than a fresh holdout, and it is written as such. History is short, so each is judged on its whole record as clusters 70 and 71 were: Sharpe above 0.75, positive a bar late and at double cost, and above the mean of 30 random-side controls through the same entries and exits. Before-cost Sharpe is printed beside it. Firm-wide trial count goes to 249. Code: `apex/statarb.py`. A pass is scored forward on paper before anything else; it is not added to any stack on this record.
### Clusters 256 and 257 results (recorded 2026-11-16)

Whole records to 2026-11-15, as registered:

| Rule | Sharpe | Before cost | A bar late | Double cost | Random-side control mean / 95th | Total | Days | Ungated, exit fixed (before cost) | Result |
|---|---|---|---|---|---|---|---|---|---|
| `twin_gated` | -0.20 | 1.80 | -0.40 | -2.17 | -1.92 / -0.20 | -0.37 % | 210 from 2026-04-20 | -2.38 (1.32) | fails |
| `lever_gated` | -2.77 | -0.56 | -2.62 | -4.64 | -3.38 / -0.28 | -1.69 % | 90 from 2026-08-17 | -5.10 (-0.58) | fails |

`twin_gap`'s gaps do close: 1.80 before cost on the gated trades, 1.32 on all of them, against a random-side control far below. The gate keeps the larger gaps and cut the loss after cost from -2.38 to -0.20, and taker fees with twice the rank slippage still take the rest. So the next question is execution, not selection: whether resting orders on both legs can be filled at these gaps without the adverse selection that sank maker execution for the stacks (reports/maker_exec_251). The tape has recorded these books since 2026-11-06; that test is registered once it holds four weeks of them. `lever_gap` has nothing before cost here: its drift does not come back inside a day. Both run forward on paper from 2026-11-16 with section 72's books. Firm-wide trial count goes to 249.

## 75. Same-asset gaps on the recorded order book: `twin_tape`, `twin_maker` and `twin_tight` (clusters 258 to 260, registered 2026-11-16 05:04 UTC, before any of them was run)

Section 74 found the twin gaps close (1.80 before cost) and blamed execution. Its cost model was the 4-hour backtest's: rank slippage of 1 to 8 bp per side, doubled. The recorder has kept every bid, ask, book snapshot and trade of the three named twins since 2026-11-05, and their measured median spreads are far smaller (SKHX 0.5 bp, SKHY 0.7, EWY 1.4, EWJ 5.4, JP225 6.7 on one hour read to plan this; nothing else was looked at). The owner asked to keep building where the edge is, so the twins are rebuilt on the tape with real prices. Section 74's four-week maker test is brought forward as a first read: eleven days is short, so this records evidence, not a verdict.

**Common to all three.** Pairs: section 74's three named twins (SKHX/SKHY, KR200/EWY, JP225/EWJ), the only twins the recorder tapes. Decisions every 5 minutes on the tape's mids, each quote no older than 30 s. Gap: log(mid a / mid b) less the median of log(close a / close b) over the last 180 closed 4-hour bars (at least 60) in `data/hl/xyz`, as `twin_gap`; after the newest stored bar the last median is held. One position per pair, each leg 1/5/1.5 of a $10,000 book (`twin_gap`'s sizing), short the rich listing and long the cheap one. Enter when |gap| clears the rule's entry and is at least 3 times the round trip at the touch (both legs' half spreads in and out plus four taker fees). Leave when the gap, signed by the side of entry, is at or under the rule's exit, or after 5 days. Fees: trade.xyz growth mode, maker 0.3 bp and taker 0.9 bp, standard 3 and 9 where a market is outside growth mode. Funding: each leg's recorded hourly funding while held, the last rate carried where the download stops. Fills reuse `apex/maker_exec.py` unchanged: a taker walks the newest recorded book; a resting order joins the back of the displayed queue, is filled only by opposite-side prints at or through its price, re-quotes each minute and crosses whatever is left at its deadline. Returns are booked on the exit day; Sharpe on daily returns with flat days at zero, x sqrt(365).

- `twin_tape` (cluster 258): entry 1 %, exit 0.25 % (`twin_gap`'s), both legs taker at the decision.
- `twin_maker` (cluster 259): the same signals, both legs resting at the touch, crossing what is unfilled after 5 minutes (maker_exec policy B). Legging is charged as it falls: each leg fills at its own time and price.
- `twin_tight` (cluster 260): entry 0.30 %, exit 0.10 %, as `twin_maker`. Real costs are a few bp, so a gap a third the size may pay; this is the one new threshold, chosen before the run.

Read as: promising when net Sharpe is above 0.75, still positive with decisions 5 minutes late and at double cost (twice the price cost against the mid and twice the fees), and above the mean of 30 controls taking random sides through the same entries and exits; fewer than 10 closed trades is too few to read. Whatever the result, all three are scored forward on paper from the live tape from 2026-11-16 (`apex/fund/statarb_shadow.py`), CANDIDATE at 12 weeks on section 72's rule, and section 74's four-week re-run on the tape stands. No stack and no account takes them on this record; the testnet has no builder markets in any case. Firm-wide trial count goes to 252. Code: `apex/twin_tape.py`.

### Clusters 258 to 260 first read (recorded 2026-11-16, tape 2026-11-06 00:00 to 2026-11-16 05:00 UTC)

| Rule | Closed trades | Sharpe | Before cost | 5 min late | Double cost | Random-side control mean / 95th | Total on $10,000 | Net bp per leg | Cost bp per leg | Resting share | Read |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `twin_tape` | 8 (2 open) | 15.06 | 16.04 | 15.90 | 13.58 | -0.61 / 6.42 | +1.12 % | 52.6 | 9.9 | 0 | too few trades to read |
| `twin_maker` | 8 (2 open) | 15.40 | 16.21 | 15.73 | 12.29 | -1.92 / 6.41 | +1.04 % | 48.5 | 13.2 | 0.60 | too few trades to read |
| `twin_tight` | 20 (3 open) | 9.89 | 12.07 | 10.36 | 6.34 | -3.38 / 3.29 | +1.17 % | 21.9 | 9.7 | 0.70 | promising |

Every closed trade of the 1 % rules made money (8 of 8); `twin_tight` won 19 of 20, the loss $2.86. The largest single trade (SKHX/SKHY entered at a 3.85 % gap on the first morning, out five days later) is $33 to $36 of each total; without it the three totals are $80, $76 and $81. At real prices the round trip costs about 10 bp per leg, against the 4-hour backtest's assumed 2 to 32 bp, so section 74's conclusion stands corrected: the gaps were never too small to pay, the cost model was too high for these markets. Resting orders did not help here: drift while waiting cost more than the spread they saved.

This is eleven days and 8 to 20 trades, so the Sharpe figures are large because the sample is short, not because they would hold at that level. The read is evidence for the forward run, not a verdict: all three are scored forward on paper from the live tape from 2026-11-16 in `apex/fund/statarb_shadow.py`, CANDIDATE at 12 weeks on section 72's rule (net gain, Sharpe above 0.5, no 10 % drawdown), and section 74's four-week re-run is now this rule on the longer tape. Nothing here can trade on the testnet, which lists no builder markets; a mainnet book would need the owner's decision after the forward verdict. Firm-wide trial count 252. Report: `reports/twin_tape_258.md`.

## 76. `stack_best`: stack_all plus the owner's three forward picks, on the testnet account (registered 2026-11-16, operations, forward only)

The owner, 2026-11-16, pointing at the estate's forward table: these "should be on the testnet with the others that are best performing". `stack_best` is `stack_all` unchanged plus `superatr_stop_1h` (PAXG), `superatr_breadth` (10 perps) and `lab_bayesian_trend` (20 perps), each at 0.12 of equity, the share each chassis rule has (`estate_shadow.OWNER_PICK_WEIGHT`). Each rule's leg is what it holds now: SuperATR's open lots at their unsold share (`tv_gold.simulate_superatr` now reports it), the lab family's side a coin a twentieth. Same targets, limits, margin target, caps and cut order as `stack_all`; the added sleeves give way first in the margin fit.

All three failed their own tests: `superatr_stop_1h` beat its controls and missed the bar on gold (cluster 214), `superatr_breadth` passed on its ten perps and failed on 21 fresh coins (219), the lab five failed 2026 (227). Their first forward week (+3.10 %, 0.00 %, +1.88 %) is one week. They trade here on the owner's instruction, not on evidence, and that is written on the stack. `stack_all` keeps running on paper as the tested-only comparison, so the difference between the two records is what the picks add. The testnet copy is switched to `stack_best` through the existing handover (section 71), the owner's message being the approval. Nothing scored changes.

**First handover, 05:37 UTC, and a fix.** The testnet copy took the account over from `stack_all` at 05:37:40 and sent one order: every added rule's leg was dropped as "below venue minimum 10". The planner (`desk.Executioner`) applied the $10 minimum in the runner's units, so on a $1,000 copy at gear 5 any leg under 1 % of equity was dropped although it would be sent at five times that size. `hl_core_exec.planner_min` now takes the geared copy's own minimum ($10 over the gear, which the venue already stated for the sleeves trigger), and the venue's per-order check still judges every order at the size really sent. Paper runners are unchanged. This affects every leg of the testnet copy, not only the picks: small legs that were skipped before now trade, so the copy follows its paper twin more closely. Loaded at the 05:52 restart, with one forced pass.

## 77. `stack_dyn`: one dynamic stack over every sleeve, governed by forward evidence (registered 2026-11-16 06:10 UTC, operations, before it ran)

The owner, 2026-11-16: test everything at once, add `hl_core` and `core_turbo_30`, switch strategies in and out of the stack on their results, run the best on the testnet and then mainnet, with the rest improving in the background. Cluster 240 already tested allocators that move weight towards what did well (inverse volatility, risk parity, a 20 % vol book): none beat fixed weights on held-out data. So this allocator is a governor, not a return chaser: fixed shares, automatic cuts, admission by evidence, and only a bounded tilt once a record exists.

**Sleeves and starting shares (each sleeve's legs as its own module produces them):** the core of `stack_max` unchanged (carry and unlocks netted, the HYPE hedge, the weekend fade); trend, ML and macro at 1.0 as in `stack_max`; `bayes_band`, `chassis_robot_breakout`, `chassis_refined_gold`, `superatr_stop_1h`, `superatr_breadth` and `lab_bayesian_trend` at 0.12 each; the other four lab families (`scalp_slayer`, `super_volume`, `scalper_dd`, `robot_momentum`) at 0, admitted only by the rule below. `hl_core` is this core (Binance carry and the HYPE hedge), so it is in every stack already. `core_turbo_30` is the carry leg at 30 % volatility: here the carry leg's multiplier, which starts at 2.0 (between cluster 54's 20 % and 30 % levels) and is throttled by cluster 54's rule, x max(0, 1 - the stack's drawdown / 25 %).

**Each day, from each sleeve's own forward record (the scorer's daily file):**
- Cut: a sleeve whose record has fallen 10 % from its peak, or whose verdict is FAILED, goes to 0 and stays out for 28 days. Automatic everywhere, mainnet included.
- Tilt: with 28 or more scored days, the multiplier is the starting share times clip(1 + 0.5 x (Sharpe - 0.5), 0.5, 1.5), the Sharpe on its whole forward record; it moves at most 0.25 of its starting share a day. Before 28 days it stays at the starting share.
- Admission: a sleeve at 0 with 28 or more days, Sharpe at least 1.0, a gain, and under 5 % drawdown enters at 0.12. On the testnet this is automatic; for mainnet it is a proposal the owner approves in the app.
- Carry: the multiplier steps +0.25 a week towards 3.0 while `core_turbo_30`'s record beats `hl_core`'s in Sharpe with under 10 % drawdown, and -0.25 a week towards 1.0 otherwise. The throttle applies every hour.

Every allocation, with its reasons, is written to `state/fund/dynamic/allocation.json` and appended to `allocation_history.jsonl`. The margin fit, limits, net caps and cut order are `stack_max`'s, so a larger carry leg is cut back by the margin fit before anything else changes. `stack_dyn` has its own paper record; the testnet copy follows it from its first pass; `stack_all` and `stack_best` keep running on paper as fixed-weight comparisons. Nothing scored changes and no holdout is read. Code: `apex/live/dynamic.py`.

**First pass and a fix (07:07 and 08:50 UTC).** The first paper pass ran the carry leg at 2.0x, which by itself used the whole margin target, and `fit_margin`'s order (`stack_max`'s: added sleeves, then the fade, then the carry) then cut the fade and every added sleeve to 0: the dynamic stack was levered carry and nothing else. The lever above 1x is now the first thing the fit gives up, and only down to 1x (`fit_margin(floors=)`, carry placed first with a floor of 1/multiplier, then `stack_max`'s order, then the carry again). The 08:50 forced pass: every sleeve and the fade whole, the carry cut to 62 % of 2.0x (about 1.24x), margin at the 0.80 target. Nothing scored changes. The testnet copy is switched to `stack_dyn` from 08:52 (owner, 2026-11-16: "running the best stuff on the testnet").

## 78. The mainnet pilot: `apex/live/mainnet.py`, disarmed until the owner arms it (registered 2026-11-16, operations)

The owner, 2026-11-16: get everything ready for mainnet with real funds; decisions taken in the app's questions: a $5,000 cap, the 10 % drawdown and 3 % day stops, cuts automatic and increases on the owner's approval, the dynamic stack. Section 49's promotion rule (a pre-registered forward result, then the owner's decision, then a mainnet venue class) is not met by any sleeve's forward record yet; this builds the venue class and the controls so that the decision is the owner's alone, made with the evidence in front of them.

- **What trades:** `stack_dyn` at `dynamic.mainnet_shares()`: never above what the owner approved, and never above the testnet allocation. Nothing approved, nothing traded (the carry lever included). A cut on the testnet allocation applies on mainnet at once.
- **Size:** the book is sized on min(account equity, cap). The cap is at most $5,000 (`HARD_CAP_USD`); a larger one is a code change. Changing the cap disarms.
- **No hedge:** a plain account cannot use spot HYPE as perp margin, so the HYPE spot-and-short sleeve stays on paper and testnet, and with it the margin model that rests on it. In its place the pilot's own risk officer limits: 2x gross, 25 % of equity a coin, turnover 4x; and the venue refuses an order that adds exposure past 80 % real margin use.
- **Stops:** 10 % from peak or a 3 % day flattens the book and holds it flat until the owner resets it (the stack runners' own 25 % and 8 % do not apply). HALT stops every order; FLATTEN closes everything. Both are one click in the app, as is disarming.
- **Keys:** an API wallet (agent) the owner creates and approves, which can trade and can never withdraw. Its key lives only in `state/mainnet/run.ps1` (from `scripts/mainnet_run.ps1.template`, never committed or read by the app) and in the loop's process. The signer is wrapped so only an order or a cancel by client id can be sent, only to mainnet, only while armed.
- **Arming:** every readiness item green (limits, both addresses, the launcher, the account readable and plain, the agent approved on it, funds, a flat start, `stack_dyn` healthy on the testnet with no failed order in 24 h, approved shares, a dry run with them in the last 24 h), then the owner types ARM MAINNET $<cap>. Each live pass re-checks readiness and disarms itself on a failure.
- **Dry run:** the first pass on a paper copy at the cap and live prices, with the approved shares (or, with none approved, a preview at the testnet allocation, which cannot arm). 2026-11-16 08:50 preview: 74 orders, 1.99x gross, all over the $10 minimum.

Verified: unit tests on fake exchanges and accounts (tests/test_mainnet.py) and the dry run and readiness check against the public mainnet API. Not verified: a signed mainnet order, which only the owner's arming can produce; the first armed pass should be watched. Nothing scored changes.

**Cap raised, 09:00 UTC.** The owner, 2026-11-16: "the mainnet account will start with 15k$ real money". `HARD_CAP_USD` and the default cap are $15,000; the arming phrase is ARM MAINNET $15,000. The limits, the 2x gross and 25 % a coin, are unchanged, so the book's dollar size triples with the cap.

**Cap back to $5,000, later the same morning.** The owner: "it can be 5k real money". `HARD_CAP_USD` and the default cap are $5,000 again; the arming phrase is ARM MAINNET $5,000.

## 79. stack_dyn weighted by confidence, and an ML allocator in shadow (registered 2026-11-16 09:05 UTC, before either ran)

The owner: "dynamic weighting upon confidence etc and ml". Section 77 kept every share fixed for 28 days, then tilted on the raw forward Sharpe. Raw Sharpe over a few weeks is mostly noise, and cluster 240 found return-chasing allocators lose out of sample, so confidence here means shrinkage, not chasing.

**Confidence (applied from today):** each sleeve's Sharpe estimate is (K x prior + n x observed) / (K + n), with K = 90 days and n its scored days, so a week of data moves the estimate by 7 % of the way and a quarter by half. Prior: 1.0 for a sleeve that passed its test (bayes_band, both chassis rules), 0.5 for a weak record (trend, ML, macro) and for a sleeve admitted on evidence, 0.0 for one that failed (the three owner picks, the lab families). Share = start x clip(1 + 0.5 x (estimate - 0.5), 0.5, 1.5), from 7 scored days, moving at most 0.25 of the start a day. Cuts, admission and the carry step are unchanged.

**ML allocator (shadow, not applied):** each day a ridge regression, fitted on every sleeve-day so far, predicts each sleeve's next-day return from its own trailing 5- and 20-day mean, 20-day volatility, drawdown and prior. Its suggested share is start x clip(1 + 0.25 x prediction / volatility, 0.5, 1.5). It is recorded beside the applied shares, and its shadow record is the return its shares would have added over the applied ones, day by day. It replaces the confidence rule on the testnet only after 56 days of that record with a gain and t >= 2; on mainnet any increase it brings is still a proposal for the owner. Firm-wide trials unchanged: no strategy is tested here, only how existing ones are sized. Code: `apex/live/dynamic.py`.

## 80. `stack_combo`: the fixed best stack and the dynamic stack combined in one book (registered 2026-11-16 09:04 UTC, operations)

The owner: "make sure we have the other best stack available, not dynamic, so they are both running combined". `stack_combo` holds every sleeve half at its fixed `stack_best` weight (section 76) and half at `stack_dyn`'s governed share (sections 77 and 79), and its carry lever half at 1x and half at the governed lever; the HYPE hedge and the weekend fade are the same core. A sleeve the dynamic half cuts keeps its fixed half. Same targets, limits, margin target, caps and cut order as `stack_dyn`, with the lever above 1x cut first. The testnet copy follows it from the next keepalive restart; the mainnet pilot (section 78) runs it, its owner-approved shares now measured against the combined ones. `stack_best` and `stack_dyn` keep their own paper records, so the three can be compared. Nothing scored changes.

## 81. The owner's switches on the dynamic stack, and notices (registered 2026-11-16, operations)

The owner: be notified when a new strategy is tested and ready, switch strategies in and out with our confirmation, and an auto mode. `dynamic.mode` is auto (a sleeve that earns admission under section 77 joins on its own, the default, as before) or confirm (it is marked READY and waits). `dynamic.set_override(sleeve, "in" | "out")` holds a sleeve in (at its starting share, 0.12 if it starts at 0) or out until cleared; a risk cut (10 % from peak or a FAILED verdict) still takes it out, and the fixed half of `stack_combo` keeps its own share. A change re-makes today's decision from yesterday's. The app's overview and Strategies page list what waits for the owner: sleeves READY in confirm mode, paper books with four weeks forward at a gain that tested well or read promising (the review list, not a promotion), and each share the dynamic stack changed that day. Every switch is a confirmed, audited control. Nothing scored changes.

## 82. Seeing all the research, and hearing when something is ready (registered 2026-11-16, operations)

The owner: other strategies may be doing better and should be visible; be notified when one is ready. Nothing scored changes. The Strategies page adds three things. First, the stacks side by side, with each stack's start date and its last 24 hours, because the stacks started on different days (2026-11-05 to 11-16) and their totals do not compare. On a shared window (since 11-15) every older stack is down 0.3 to 0.9 % and the new ones 0.2 to 0.4 %. Second, the 15 best forward records, with where each runs. The leaders are core_turbo_30 (+8.9 %, 11 days), full_stack_max (+8.1 %) and core_turbo_20 (+5.9 %): leverage variants of the carry book that stack_combo already holds through its carry lever (2x today) and the stack_max paper book. Third, the research desk: the 14 desk books (twap_follow leads at +1.9 % on 4 scored days), the signal cells against their t bar (learner gbm_24 on crypto, t 5.16 on 6 days, above the 3.9 bar; its first formal look is at 28 days, and its tradable book gbm_day is +0.1 %), the xyz opening range and the Kronos model. hl_core shows as held by every stack that holds binance_carry and hype_carry, its two halves. The hourly tick refreshes the mainnet readiness list (read only) and announces each new notice once, through the alert channel the health checks already use (a pop-up on the PC, and a phone push when APEX_ALERT_URL is set): a strategy ready for review or confirmation, and every admission or cut. A share's ordinary daily move is shown in the app only.
## 83. Phones: the Control Center on the owner's and the team's phones (registered 2026-11-16, operations)

The owner chose a private network (Tailscale) and view-only team phones. The server still listens on 127.0.0.1 only. With phone access on, `tailscale serve` answers https://<this PC>.<tailnet>.ts.net inside the owner's tailnet, never Funnel, and the server answers that host name only while `state/app/remote.json` says on. Links: the owner link (state/app/token) has every control; each team member gets their own link (`state/app/viewers.json`) that opens every page and no control. The server refuses a team link's posts (403, audited as view_only.refused) and the owner-only /api/phone, and a team page never carries the owner token. A removed link stops at once. On a phone the link stays in the address bar, so Add to Home Screen saves an icon that opens signed in (a web manifest and home-screen icons ship with the app). Controls are audited with the Tailscale login of whoever used them. Nothing scored or traded changes.
## 84. The trading desk: live trades, positions, P&L and win rates (registered 2026-11-16, operations)

The owner: show the live trades and closed positions with P&L and win rates, by book and combined, as the app's home page. `apex/app/trading.py`, read only. The live account (Hyperliquid testnet now, mainnet once armed) is read from the exchange's own fills (`userFills`): each closing fill carries the exchange's closed P&L and fee, closing fills of one coin in one hour make one closed position, and its P&L is net of those fees. A testnet journal cannot rebuild the account, because the copy trades at a gear that has changed over time. Each paper book is rebuilt from its journal's fills at average cost; the rebuilt holdings match each paper venue exactly, and the HYPE hedge's spot leg is shown beside its short perp. Paper trade P&L leaves out funding and fees, which are in the book's equity. A strategy's win rate is its share of winning days. First reading (2026-11-16): the testnet account has 406 fills and 114 closed positions, 39 % won, -$16.36 net of $4.54 fees, with +$36 open; the eleven paper books have 258 closed, 50 % won; combined 47 %. Nothing scored or traded changes.
Amendment to 84 (2026-11-16, the owner: the dashboard P&L is the live account only, testnet now and real money once armed, over the last two days). The headline is one account: the testnet account until mainnet is armed, then the mainnet account (`desk()["active"]`); paper books are a separate tab and never mixed into it. Periods: 24 hours, 2 days (the default), 7 days, all time. A live position is followed exactly from the fill that opens it to the fill that closes it, using the position before each fill that the exchange reports (startPosition); its P&L is the exchange's closed P&L less every fee on it, opening fees included, plus the funding paid while it was open. Fills and funding are read page by page from the account's start, so mainnet history is never cut at 2,000 fills. Testnet equity is the perp account (its spot wallet holds faucet HYPE and test tokens the system never traded); mainnet adds spot balances at mid, so the HYPE hedge counts. The chart is Hyperliquid's own P&L and account-value history. Readings at registration: all time, 120 closed, 21.7 % won, closed P&L -$15.14, fees $4.54, funding +$17.48, net -$2.20; last 2 days, 15 closed, 40 % won, net +$12.25. A low closed-position win rate with positive funding is what a carry book looks like: it is paid to hold, not to be right on price.
Second amendment to 84 (2026-11-16, the owner: the testnet win rate counts from yesterday). The desk's headline period is the account's tracking start: for the testnet account 2026-11-15 00:00 in Bali (2026-11-14 16:00 UTC; state/app/desk.json "testnet_since" moves it), for the mainnet account its first fill. 24 hours, 7 days and all time remain as views. At the change: since 15 November, 15 closed, 6 won (40 %), closed P&L +$7.41, fees $3.04, funding +$7.61, net +$11.98.
## 85. Before real money: alerts on the phone, risk, costs, benchmarks, export, a scaling draft (registered 2026-11-16, operations)

The owner asked for everything that should be in place before real money. Nothing scored or traded changes. (1) Phone alerts without editing the environment: `apex/alert_config.py` reads `state/app/alerts.json`, set on the Phones & alerts page (a private ntfy topic with a long random name, a test button); the health alerts, the notices of section 82 and a morning summary (`apex/app/daily.py`, once a day after 00:00 UTC, 08:00 in Bali, only when phone alerts are on) use it. (2) The offline watchdog: fund_tick now sends the hourly heartbeat (it only ran in hl_tick, which is not scheduled), to the healthchecks.io address saved on the same page. (3) The desk's Risk tab: distance to the 10 % drawdown and 3 % day stops, leverage, gross and net, the largest positions against the 25 % cap, the nearest liquidations; and execution costs since tracking began (testnet: fees 4.5 bp of traded value, every fill a taker, slippage against the mid 4.3 bp mean, 0 median, over 226 orders). The testnet reads 4.4x leverage because the copy runs at 5x the paper book so its orders clear the $10 minimum; it is near neutral (net +$15); real money is capped at 2x. (4) Benchmarks from Hyperliquid mainnet's public data: BTC over the same period (-2.1 % since 15 November) and the HLP vault's current yearly rate (19.9 %), the passive alternative. (5) An accounting export: every fill, funding payment and closed position as CSV. (6) Plain words: the stack count reads "proven strategies", and the test labels read proven, promising, small edge, variant, didn't pass. (7) A scaling plan on Go live, marked as the owner's draft: a first week at half the testnet shares with costs compared daily, full pilot after 7 days within limits and live costs at most 1.5x the testnet's, $10,000 after 8 weeks net positive with drawdown under 6 %, $25,000 after the 12-week verdicts, and a step back on any stop or two losing weeks. Each step is the owner's approval.

## 86. Portfolio: several accounts and an allocation builder (registered 2026-11-16, operations)

`apex/app/portfolio.py` and the Portfolio page. Accounts: the testnet account and the mainnet pilot always, plus accounts the owner adds to watch (read from the exchange, no orders, no keys); real money and testnet totals are kept apart. Running a stack on a further account is a separate registration and approval, as the pilot was. The builder takes each strategy's daily forward returns (hl_shadow and statarb_shadow, 54 series, 8 to 11 days) and, on the page, combines a pick at equal weights, risk-balanced (inverse volatility) or return-weighted (mean over variance), never more than 40 % in one; it shows the mix's return, volatility, worst drawdown, diversification, the growth of the mix against its parts and the correlation between picks. Sharpe and the yearly pace are greyed until 30 shared days. "Suggest a mix" takes the best risk-adjusted strategies that are not sizing variants and adds one only if its correlation with each pick is under 0.7. Saved plans are drafts: a plan trades only after it is registered and approved.

Amendment 2026-11-17 (85, risk and security audit). Mainnet enforcement re-checked: $5,000 hard cap, 10 % drawdown and 3 % day stops (hx.watch every 5 minutes), 2x gross / 25 % per coin / 4x turnover, 80 % margin ceiling, price band per order, signer limited to order and cancelByCloid on mainnet while armed. tests/test_mainnet.py now asserts the pass carries these limits. Go live shows "What real money will run" (stack_combo by family with today's shares), the hard shut-offs and an owner security checklist. Open gap, proposed and not built: the stops run on this PC, so while it is off nothing closes positions; exchange-side protective stop orders would. That changes real-money execution and needs the owner's approval and its own registration.

Amendment 2026-11-17 (86, builder v2). Methods: risk-balanced (equal risk contribution on a covariance whose correlations are shrunk towards their average, more with fewer days), lowest risk, best risk-adjusted (returns shrunk by T/(T+90)), equal, inverse volatility; long only with a per-strategy cap. Shows each pick's share of risk, a risk/return scatter, and a 1,000-path one-year bootstrap (percentiles, drawdowns, share of paths that hit the 10 % stop). "The live stack" preset loads the strategies the testnet runner holds (portfolio.live_stack). Descriptive only: nothing on the page trades.

Amendment 2026-11-17 (78, the mainnet pilot before arming; owner: "make sure it's right for when we are on mainnet"). Nothing is armed; these change what an armed loop would do.
- **A fault mid-flight holds, it does not disarm.** The rule "each live pass re-checks readiness and disarms itself on a failure" ended the loop on any failed item, including one unanswered account read or a testnet twin that missed its hour, and left open real positions with no stop running (the testnet API was unreachable 00:20-02:20 UTC this morning: that alone would have done it). `SOFT_ITEMS` (account unreadable, testnet twin unhealthy) now hold: unreadable account, the pass waits and tries again in five minutes; unhealthy twin, the pass runs as stops-only (limits_only) and trades nothing new. The owner's phone is told after 15 minutes. Any other failed item still disarms, and now alerts at once.
- **Unified account accepted** (`MODES_OK`), read as measured on the testnet account the same day: equity is the spot USDC (the perp accountValue is the margin posted from it), refused if the spot USDC does not cover the perp value. Portfolio margin stays refused.
- **within_cap**, at arming only: refused while the account holds more than 2 % over the cap, because the book and its stops read min(equity, cap) and money above the cap is outside the stops. For the same reason, once profits carry equity past the cap, the 10 % stop is measured from the cap, not from the higher peak.
- **Thin books are a testnet matter.** The dry run's 76 orders ($9,952 at the $5,000 cap, $18 to $382 each) against mainnet's own books, 07:02 UTC: all 76 fit within the 0.5 % a mainnet order may pay; the thinnest (RUNE) rests 30 times the order, the median 630 times; median spread 2.9 bp, widest 23 bp. Shown on Go live (trading.mainnet_liquidity). The mainnet venue is unchanged: a market IOC within 0.5 % and the 1 % price band. The testnet's book-reading execution (stack_testnet.book_slippage) is not used on mainnet.
- **Position size limits are a testnet matter too.** Hyperliquid refuses an order that takes a position past the size its leverage tier allows. On mainnet the lowest such limit among the dry run's markets is $3,000,000 (ARB) against a largest position of $382 (trading.size_limits, shown on Go live). On the testnet it is about $10,000 at 10x: at gear 5 on the $203k account AVAX and ICP were refused there (06:52 UTC, counted as 2 failed orders). The refusal is a venue skip (TIER_SKIP), never a failed order: the position stays at the size the testnet allows. The copy's signer sends only orders and cancels, so it does not change leverage on its own; with the owner's switch (state/testnet/LEVERAGE_AUTO, "Lower leverage at a size limit" on the Testnet page) it may send one more action, a cut of one notch in that market's cross leverage (testnet_check.leverage_cut_allowed), and the order goes again next cycle. Lower leverage means more margin posted for that position; the 80 % margin ceiling is unchanged. The mainnet signer is untouched.
- **Gear glide (testnet).** `testnet.gear_glide` moves the gear to a target one step now and one step an hour (the app's warm thread, between :30 and :50), so a change of gear trades a fifth of the book or less each pass on thin testnet books. Setting the gear outright ends a glide. Not started by anyone yet: the gear is 5.

Amendment 2026-11-17, later (owner: "make sure we don't have failed orders ... it shouldn't be shadowed and make our data stale and not trade the signal"; "why is only 18 % of the margin used"; "we lost almost 50 % of the profit"). Measured on the testnet account, 07:40-07:55 UTC, gear 5, equity $203k.
- **What the testnet can hold.** Every testnet book reads about $3,000 to $5,800 a side within 0.9 % (BTC $3,700, ETH $4,300; trading.testnet_markets, shown on the Testnet page as "Every leg, and where it trades"). The stack's own book at 1x is $532k: the HYPE hedge $204k (simulated by design; the testnet's HYPE is isolated-only, has no book, and is priced 47 % from mainnet), $126k in markets the testnet does not list (TRX, BCH, XRP, DOT, LINK and every builder market), and about $200k in markets it does list. Of those 50 markets, one order fills 29 legs at 1x, 18 at 2x, 11 at 3x and 8 at 5x. So the account at gear 5 holds the smaller legs at five times their weight and the larger ones not at all. Margin in use is 18 % because $257k of positions at the exchange's 3-20x leverage posts $37k; more cannot be put on because the books cannot fill or close it, not because the margin is missing.
- **Three ways a signal went untraded, fixed.** (1) A leg on the shadow stayed there until the strategy closed it, so BTC, XLM, TAO, SUI, JUP, PYTH, LDO, MEGA and FET had been simulated since 2026-11-15 on working books; and a market whose order found nobody stayed off the account for 24 h. Now `StackTestnetVenue.readmit` reads the book of every simulated leg the testnet lists in cross margin each hourly pass: with half the leg (at the gear) on each side inside 0.9 %, a testnet price within 5 % of mainnet's and two hours since an order of its found nobody, the shadow closes the leg on paper and the account opens it in the same (forced) pass; six markets a pass at most. First pass 07:52: FET and CHIP returned. (2) An isolated-only market the account did not hold had its weight set to zero and nothing held it: ASTER, ZK, ZRO, W and CASHCAT, 9 % of the book, traded nowhere. `balance_real` now hands such a leg to the shadow (same pass: all five opened there). (3) The size-limit refusals above were counted as failures. Since the reset only two kinds of failed order occurred: 25 thin-book rejections (none since the book is read first, 06:37) and 11 size-limit refusals (now skips). The 07:52 pass: 12 orders, 0 failed.
- **Today's P&L is mostly the testnet's own footprint.** Since the reset at 04:32 UTC: $418k traded in 164 fills, $183 fees, $1,517 lost to the distance between fills and mids (36 bp a trade against a median 2.9 bp spread on mainnet at the pilot's sizes). The open P&L of +$423 contains +$1,259 that exists only because the testnet's price differs from mainnet's on what is held (shorts priced below mainnet, longs above: the account's own orders move these books; MORPHO alone +$438 on a market with $8.7k daily volume and $34.8k open interest, where the 4,680 MORPHO short is a fifth of all open interest and no sell order rests within 2 %, so it cannot be closed). The equity high of +$809 at 06:31 was a one-minute jump of $515 when the MORPHO testnet price fell; from there to +$42 at 07:55 the account paid $792 in slippage and $52 in fees, $651 of it in the 06:37 pass that closed seven positions stuck in dead markets. The paper runner (mainnet prices) is +0.12 % on the day. No profit-lock rule is added: closing to "bank" a testnet high pays the same thin-book cost again, the gain being banked is not a mainnet gain, and a rule that cuts winners is a new trial to register and score forward like any other.
- **Mainnet dry run tells the truth about builder markets.** The mainnet venue lists Hyperliquid's own perps; a builder market (xyz:) keeps its collateral apart and the live pass skips it ("not listed on this venue"). The dry run used a paper venue that listed them, so it showed 76 orders and 1.99x. It now applies the same rule: 66 orders, $8,956, 1.79x, and names the skipped markets (dry_run.builder_skipped, shown on Go live). None of the 66 is isolated-only on mainnet.

Amendment 2026-11-17, drift audit and the gear (owner: "+$800 to -$150 ... surely something should have closed them in profit ... make sure we haven't drifted"; then "you make the best call ... best set up and optimal"; "mirror our performance on mainnet").
- **No strategy drift.** No file that makes signals, weights or risk decisions changed since before 2026-11-17 00:00 UTC (dynamic.py, hl_core_exec.py, the sleeves, desk/risk.py: untouched; the day's commits are the app, the testnet copy's execution, and the mainnet loop). The stack runner has never had a take-profit; it holds its targets. The mainnet dry run's 65 legs shared with the paper stack are on the same side at the same weight to within 0.2 % of equity (BTC -7.76 % paper, -7.64 % mainnet; PAXG -6.23 / -6.29; AVAX +5.80 / +5.97), gross 1.79x against the paper book's 1.76x without the hedge and the builder markets.
- **What did change: how often the copy traded.** With $1,000 the copy traded 4 times in 20 hours (2026-11-16) and otherwise watched; its orders were $10 to $50 and filled at the market. With $203k it traded on all 10 passes from 04:40 to 07:53. Three causes. A pass with a failed order is not "done" (hl_core_exec.did_its_job), so the sleeves' applied record is not saved and the next pass trades again: 8 of the 10 passes had failures (thin-book and size-limit refusals). A market skipped by the venue kept its old record, which makes the next hour a trading hour (the 78-of-78 pattern of 11-09 to 11-12, fixed then for under-minimum skips only): `UNDER_MIN` now also holds BOOK_SKIP and TIER_SKIP. And five loop restarts and two forced passes during the day's fixes each ran a pass. After the first clean pass (07:52, 0 failed) the 08:20 and 08:23 passes watched, as on the 16th.
- **A part-filled leg is finished within three hours** (stack_testnet.PARTIAL): an opening order the book fills under 90 % asks the next hourly pass to trade, three hours running at most for one market.
- **Gear 1, by glide** (owner's delegation). Measured 08:26 UTC on the 50 markets the testnet lists in cross margin, the share of that $200k book (at 1x) whose leg fits within two orders: 1x 68 % (41 markets, $136k real), 1.5x 39 % ($118k), 2x 31 % (29 markets, $126k), 3x 10 %, 5x 5 % (14 markets). So 1x holds the most money in positions the books can fill and close, at the stack's own weights, which is also how the mainnet pilot runs. `testnet.gear_glide` to 1 started 08:29 (step to 4x, traded by a forced pass); each step now sets FORCE, since a new gear alone trades nothing. Expected at 12:20 UTC. The performance count is to be restarted once the book has settled at 1x, not by flattening the account (a flatten pays the thin-book cost on $270k twice).
- **What the mainnet pilot does not hold, stated once:** the HYPE spot-and-short hedge (section 78: a plain account cannot post spot HYPE as margin; forward 12 days, `hype_carry` alone +0.16 %, so it is structure rather than the source of return) and the builder markets (about 10 % of the book). Everything else is the same code, the same sleeves at the owner-approved shares (9 approved, carry 1.5x, none waiting), no gear.

Amendment 2026-11-17, builder markets in the pilot (owner: "the commodities, indices and fx should be in the pilot if it checks out"). Checked with public reads (trading.builder_check, /api/builder/check); nothing is armed and no address is entered.
- **What checks out.** All ten builder legs the stack holds are listed on mainnet's xyz dex, quoted in USDC (collateral token 0). At the pilot's sizes ($57 to $290) the books rest $63k to $6.8M within 0.5 %, spreads 0.1 to 6.5 bp. The installed ccxt (4.5.45) lists 145 xyz markets by default and maps `xyz:CL` to `XYZ-CL/USDC:USDC`. Under Hyperliquid's unified account one USDC balance backs its own perps and the xyz dex's cross-margin positions (Hyperliquid docs, account abstraction modes); a standard account keeps a separate balance on each dex, and moving money there is a transfer the loop's signer can never send.
- **What does not, yet.** (1) Six of the ten take isolated margin only (EUR, JPY at 50x; COPPER, EWJ, TLT at 20x; NATGAS at 10x). An isolated position opens at the account's leverage for that market, and how a unified account reports isolated margin in the spot balance has not been measured; at $795 of such legs a third of it missing from the equity the stops read would look like a 5 % loss and trip the 3 % day stop. (2) The testnet's xyz books are empty (CL, COPPER, EUR, JPY, NATGAS: no orders; SILVER and XYZ100: 17 to 20 % wide), so this path cannot be rehearsed: the first live order is its first test. (3) Builder markets charge about twice the taker fee (9 bp against 4.5 bp).
- **What the pilot now does** (`mainnet.builder_markets`, `MainnetVenue`): with `builder` on (default) and the account unified, the cross-margin builder markets ccxt lists are tradable: CL, SILVER, SP500, XYZ100 on the day, $323 of the first pass, which goes from 66 orders at 1.79x to 70 at 1.86x. The six isolated-only markets stay out until (1) is measured on the live account. A builder market's failed opening order writes state/mainnet/BUILDER_OFF and alerts the owner; no new builder market opens until the file is removed, and the rest of the book trades. Positions on the xyz dex are read whatever the mode, so one is always in the book, in the flat-start check, priced and closable. Under a unified account the margin in use is the exchange's hold on the USDC balance.

Amendment 2026-11-17 09:42 UTC, the performance count reset (owner: "reset the performance data and win rate now"). The testnet account's count starts at $202,316.21, read at 09:42:49 UTC (state/app/desk.json; the 04:32 reset is kept there under previous_resets). No position was closed: the 29 positions held then are counted as if opened at their marks then (testnet_baseline_positions), so closed-trade P&L, win rate and P&L by market start at zero along with the equity count (trading.episodes with rebase; the exchange's own closed P&L is figured from the original entry and would carry gains and losses from before). Testnet fill statistics count from the same time. Unchanged: the strategies' paper records (they set each sleeve's share and the forward verdicts, and are scored at mainnet prices), the testnet copy's own risk state (peak, day start: its stops), and the positions table, which shows each position's P&L from its real entry as the exchange does. First reading after the reset: -$42.04, and P&L by market summed to the same -$42.04.

Amendment 2026-11-17, the allocator's admission rule and a gap in the forward records (owner: "make sure we are still testing all the new ideas ... able to come in and out of the stacks ... don't start degrading the stack"). Checked: the hourly tick ran clean at 10:07 UTC; 73 forward records are kept (55 Hyperliquid books, 11 estate rules, 7 same-asset and pair rules; three of them empty, below); the allocator ran at 00:09 with 13 sleeves, three shares raised by confidence, the ML allocator at 29 of 60 sleeve-days in shadow.
- **Admission needs days with a position (section 77, stricter).** A record of one winning day and 27 idle ones has a Sharpe of sqrt(365/28) = 3.6 whatever that day made, a gain and no drawdown, so it met every test of admission. `lab_scalp_slayer` and `lab_super_volume` are exactly that today (one closed trade each, Sharpe shown 7.22 at 7 days, which is sqrt(365/7)): both would have entered the testnet stack automatically on 2026-12-07. A zero-share sleeve now also needs `ADMIT_ACTIVE` = 10 days on which its record moved. Nothing already in a stack is judged by this; cuts, tilts and the carry step are unchanged. No trial: this is how sleeves are sized, not a strategy.
- **Open: three records never store a day.** `estate_shadow` books a trade on its entry day and stores a day only once it is final, so a rule that has held one position since its start stores nothing: `superatr_breadth` (6 open trades since 2026-11-09), `lab_robot_momentum`, `lab_blend`: 0 stored days after 8. For the last two that only delays a verdict. `superatr_breadth` is in the running stacks at 0.12 on the owner's instruction, and with no record the allocator's 10 % drawdown cut cannot see it. Proposed, not done: a provisional daily mark of open trades, used for cuts only and never stored as the scored record. Until then its size is bounded by its 0.12 share and by the stack's own stops.
- **The mainnet margin check shares a reading for 5 seconds** (section 78): see docs/ARCHITECTURE_REVIEW.md. The ceiling (80 %) and every other limit are unchanged; not armed.

Registered 2026-11-18, before any of this code was loaded on the PC. Built 2026-11-17 by seven builders in a cloud workspace (FOUNDRY spec apex-prelaunch), reviewed by an independent reviewer and a security auditor, fixed, full suite 2,312 passed there. Loading the code changes nothing the stack decides, and every item is off until its own switch is set, with one exception: scripts/keepalive.ps1 starts the quiet-loop watcher (apex.live.quiet_alert --loop) without a flag; it holds no key and does and sends nothing while mainnet is not armed. Unflagged changes to the testnet loop: one exchange object per process, connections idle over 30 s reopened, extra timing fields. Review fixes included: both signers refuse an order action whose orders are not a list; the stops switch is on only as JSON true; mainnet is one exact https host; an ARMED made on another machine tells the owner once and shows red; the watcher leaves another machine's ARMED and dead-man message alone; alert errors are recorded without the ntfy topic; the evidence copy leaves the app's owner token, viewer links, remote host and alert topic. Left for the owner: whether a self-disarm should keep the exchange stops resting (it cancels them, as specified); an ARMED with no machine name is accepted (close before a server). Nothing here has run against a live exchange or on Windows before this date.

## 87. Testnet order path: one exchange object per loop process; a cycle's orders in one action behind `state/testnet/BATCH` (registered 2026-11-18, operations, nothing scored changes)

B4: `stack_testnet --loop` keeps its ccxt object (rebuilt after 6 h, a new listing, a mode change, a tick/size refusal or a failed start). B5: with the owner's file `state/testnet/BATCH`, the real perp orders of a cycle go in one signed action (at most 40, one per market, `expiresAfter` 15 s); each order keeps the gate, the margin line, the book read, the price band, its cloid, its fills line and its fee. A batch with no answer is established by cloid before anything is resent. No file: unchanged. Testnet only; mainnet does not read the file. `fast_watch` reads on the kept-alive connection; a connection idle over 30 s is reopened (this last applies to every user of `http_keepalive`, the mainnet loop included). Status gains `first_order_s`, `per_order_s`, `batch`.
Not verified: nothing has run against the live testnet. Unproven there: that the exchange accepts the `expiresAfter` signature, the order-status-by-cloid shapes, the ordering of reductions before openings inside one action. No timing has been measured.

## 88. Protective stops resting on the exchange (registered 2026-11-18, operations, off; amends 78 and 85)

`apex/live/exch_stops.py`. With `exch_stops` true in state/mainnet/config.json (default false) each mainnet pass ends by leaving one reduce-only stop-market trigger order (tpsl sl, mark-price trigger) for every open position at `exch_stop_pct` from the mid (default 0.20, refused outside 0.10 to 0.50), replaced only on a size change or a mid move of more than a quarter of the distance; a closed position's stop is cancelled in the same pass; FLATTEN and a disarm by the loop itself cancel all of them first. The signer still sends only `order` and `cancelByCloid`, and now refuses every trigger order except that stop (before this date any `order` action passed, a trigger included). The distance is wide on purpose: the book is long and short at about 1.86x gross and a tight stop on one leg would break the hedge on an ordinary move. Signals, weights and the 10 % and 3 % limits are unchanged and act first while the loop runs.
Testnet rehearsal: the testnet copy syncs the same stops behind `state/testnet/EXCH_STOPS`; its signer passes a trigger order only as that stop and only while the file exists.
Not verified: a signed stop on either network; whether the $10 minimum applies to a reduce-only trigger; how builder-dex stops are listed. Known gap: a disarm from the app or a cap change does NOT cancel resting stops (the key lives only in the loop); the owner is told once and the stops stay, reduce-only. Switching it on for mainnet is the owner's decision after the testnet rehearsal.

## 89. Quiet-loop alert, latency line, provisional mark for cuts (registered 2026-11-18, operations; amends 77, 78, 85)

(1) `apex/live/quiet_alert.py`, its own loop, started by keepalive.ps1 without a flag (see the note at the top) and restarted with the testnet loops by `state\\testnet\\RESTART`: mainnet ARMED and no completed limit check for 12 minutes alerts the owner once, then reminders at 1 h, 2 h, 4 h and every 6 h, and one all-clear. Nothing while unarmed; paused under HALT. Optional off-machine dead-man through ntfy's scheduled messages (`"deadman": true` in state/app/alerts.json, default off): a delayed message is re-sent every 15 minutes and arrives only if the machine stops. (2) One latency probe line an hour to state/app/latency.jsonl. (3) Provisional mark: with `state/fund/dynamic/MARK_CUTS` present, a sleeve with no stored day is cut for 28 days when its mark of open trades is 10 % down. The mark is never stored in a scored record, never read for admission, tilt or statistics, and no share may exceed what the unmarked rule gives. Stricter only; no trial.
Not verified: no message has been sent to ntfy; nothing has run on Windows.

## 90. A profit lock on `stack_combo`, paper only: `combo_lock_40`, `combo_lock_25`, `combo_ratchet_40` (clusters 261 to 263, registered 2026-11-18 before any mark was scored)

The owner: "+$800 to -$150 ... surely something should have closed them in profit". No stack has a take-profit and none gets one here. `apex/profit_lock.py` reads stack_combo's paper book after each hourly pass: no orders, no capital. The day's gain is paper equity over its first mark of the UTC day; the peak is the highest gain at any mark so far. Once the peak has reached the level and the gain is at or under half the peak: `combo_lock_40` (+0.40 %) is flat for the rest of the UTC day; `combo_lock_25` the same at +0.25 %; `combo_ratchet_40` (+0.40 %) holds half the book, one cut a day, never flat. Each is back at the full book at the next day's first mark. A variant earns its scale times stack_combo's paper return and pays the paper stack's costs on what it trades (6.5 bp perps, 9 bp spot). Scored from the first full UTC day after it is loaded. Verdict as the 12-week builder books: FAILED at any time on a 10 % drawdown; at 12 weeks CANDIDATE with a net gain, Sharpe above 0.5 and Sharpe above stack_combo's own paper book over the same days, else FAILED. CANDIDATE changes nothing: a lock in any stack is a new registration and the owner's decision. No backtest was run. Known before it runs: going flat and returning pays for the whole book twice, about 0.26 % of equity at 2x gross, against a 0.40 % trigger. Trial count 252 to 255.

## 91. `twin_exec`: an execution rehearsal of `twin_tight` on the live feed, paper only (registered 2026-11-18, operations, before it ran; no new trial)

Rule, thresholds, gate, baseline, sizes and the 5-minute cadence are imported from `apex/twin_tape.py` (cluster 260), not copied. Fixed differences: quotes at most 2 s old (a step waits up to 30 s, else it is skipped); both legs crossed in one action instead of resting; 9 bp a side charged, with the registered fee schedule's figure recorded beside it; protections the tape book lacks (failed-pair unwind, thin-book check, caps of $2,800 a pair and $10,000 in total, 3 failed pairs a day, a $300 daily loss stop, HALT). Only a paper venue exists in the module. Not started unasked: keepalive.ps1 starts it only while `state/twin_exec/RUN` exists. Its record may be used to measure execution: whether entries match the tape's, what both legs cost against the decision mid, failed pairs, feed gaps. It may not be used as evidence for or against the edge, to replace or shorten the 12-week forward record, or to tune any parameter. A live venue needs the verdict, the isolated-margin measurement and the owner's decision, registered separately.
Not verified: it has never run against the live feed.

## 92. Full-rate cross-venue quotes: a measurement, not a trial (registered 2026-11-18; no trial count change)

`apex.fullrate` records full-rate best bid and offer and trades for BTC, ETH, SOL, HYPE, XRP, DOGE on Hyperliquid and Binance USD-M futures to data/fullrate (public data, no keys; 1.5 GB a day, 21 days kept; off until `state/fullrate/RUN` exists). `apex.fullrate_study` reports, per market, the time the cross-venue gap is above round-trip cost (2 x (4.5 bp + Binance taker 5 bp) + priority fee, over a trailing 300 s basis), how long gaps last, and the share still above cost after 5, 50, 126 and 250 ms plus one 70 ms block (assumption: cancels are processed before takers). These parameters are fixed before any data. It cannot prove fills and decides nothing. The tier-3 gate in ARCHITECTURE_REVIEW reads only a Tokyo recording of at least 14 days: a recording from Bali cannot answer the 5 and 50 ms columns.
Not verified: no live connection was made; the Binance aggTrade field names are unconfirmed (a missing field is counted as a bad message, never written as a wrong row).

## 93. `ma50_trend`: a 50-day moving-average timing rule, forward only (cluster 264, registered 2026-11-18, before any forward bar)

The owner, 2026-11-18, asked to test a moving-average timing rule from a social post. The research (`research/ma_timing/`) is a look, not a test: on US stocks and the underlyings of Hyperliquid's stock perps over 10 years the 30-day rule lost to holding everywhere at real costs. On Hyperliquid's own crypto perps 2020-26 (10 coins, `results_hl.csv`), long-or-cash at 50 days, 6.5 bp a switch, ended above holding on 8 of 10 (ending value over holding's: AVAX 14.4, SUI 10.2, DOGE 4.0, ETH 3.6, BTC 2.9, SOL 2.9, BNB 2.2, LINK 1.2; XRP 1.00 and HYPE 0.53 did not) with a smaller drawdown on all 10. **That is not evidence for this rule:** 50 was picked after seeing six lengths (10, 20, 30, 50, 100, 200) and two modes (long/cash, long/short), with and without funding; most of each history had no funding file and was charged the resting rate (BTC: 2,044 of 2,219 days); and the idea is cluster 59's `majors_trend`, which failed (trend lowered risk and return about equally, no gain over holding). So there is no development or holdout claim: it is registered as a forward record only.

**Rule.** For each of the 20 estate lab coins (`estate_shadow.LAB_COINS`, the coins bayes_band and the lab books use: 9 of them were in the research, 11 were not), a fixed slot of 1/20 of capital: long while the coin's UTC daily close (the close of its 23:00 1-hour bar on Hyperliquid's own candles, `data/live_estate`) is above the simple average of its last 50 daily closes, that day included; else cash. Decided at the daily close, held through the next UTC day. 4.5 bp of the slot per switch, in or out: 9 bp a round trip, the lab rules' charge (set before the first forward bar; the first draft of this section charged 9 bp a switch). While long the slot pays Hyperliquid's hourly funding (estate_shadow's source: the crypto book's feed, else the estate's own); a settlement is charged on what was held just before it. Cash earns nothing. A coin with fewer than 50 closes, with stale bars or not listed is cash; a missing coin never levers up the others. The record starts flat on 2026-11-19 00:00 UTC.

**Controls.** A: the same 20 slots always held from the start, net of the same entry cost and funding (stored beside it, `ma50_trend_hold_daily.parquet`). B: 100 timings with each coin's in/out sequence shifted round in time by 30+ days, as bayes_band's controls, scored on the same stored days.

**Verdict at 26 weeks from 2026-11-19** (due 2027-05-20): CANDIDATE only if the daily Sharpe net of costs and funding is >= 0.75 AND above control A's AND above control B's 95th percentile; otherwise FAILED. CANDIDATE changes nothing by itself: the rule is in no stack and no allocator list, and funding it or adding it anywhere is the owner's separate decision, recorded in apex/registry.py.

Scored hourly with the estate rules (`apex/fund/ma_trend.py`, called from `estate_shadow.run`): daily rows to `state/fund/estate/ma50_trend_daily.parquet`, appended once the day is final on every live coin and its funding is in, never rewritten. One new trial: trial count 255 to 256.
Not verified: it has not run on the PC's venue data; only on synthetic bars in tests/test_ma_trend.py.

## 94. The testnet copy's exits, funding and limits, and the allocator's warm-up (2026-11-18, the owner's go; operations, no new trial)

The owner, after a -$1,246 day on the testnet account: "make all the correct fixes so we stop encountering these errors". A forensic read of every fill and funding payment since the reset found the strategy's own result in line with its paper book at mainnet prices (-0.37 %), and three testnet artefacts on top: $479.09 of testnet funding (mainnet's rates on the same positions came to about +$4), closes the testnet's thin books refused for hours (MORPHO, WLFI, AERO, XPL), and fills 35-43 bp off mainnet's prices. Changes, none to a target, signal, weight or limit threshold. Amended the same day after an independent review (part fills, the retry pass, unread funding, the mainnet pilot).

On every venue that states a minimum order, so the testnet copy and the mainnet pilot alike (stack_exec.run, hl_core_exec.cycle; paper runners state none and are unchanged):
- A reduce-only order that found nothing on its book (BOOK_SKIP), or filled less than 99 % of its size (EXIT_FILLED; above that is the venue's size rounding), is due again the next hour: last_run.json `exits_due` holds {coin: hourly passes due} while the coin is held, and the coin is never counted as applied. Before, a skipped or part-filled close counted as done and waited up to 20 hours (RUN_EVERY_H). An order under the venue's minimum is not due: no hour can trade it.
- When a due reduction is the only reason to trade, the pass sends that reduction alone (cycle `only_reduce`): each due coin moves towards its target only if that takes exposure off, every other leg is held where it is, the HYPE spot is not traded, last_traded and the sleeves' extra_applied stand (a due exit now done is recorded as applied), and the cycle journals `exited` (tag `-exit`). A halt or flatten still closes everything. A sleeve's own due exit is not a sleeve signal.
- A reduction due for 2 or more hourly passes (EXIT_DUE_ALERT; whole closes, trims and part fills) alerts: in hl_status for the testnet copy, and from the mainnet loop.
- On every venue, paper included (where only an unpriced position can be left): a flatten that leaves positions open journals `flatten_incomplete` with `unclosed` (the count) and `flatten_left`, not `flattened`; a leftover worth less than the venue's minimum order (dust, such as SPX's $0.37) does not count, an unpriced one does. It is not counted as a failed order (mainnet.testnet_health would then block go-live on a thin-book artefact). hl_status alerts on it for the testnet copy and the app shows it as bad.
- The drawdown and day-loss limits are checked twice: on the book's equity as before, and on the account's own value (`limit_equity`): on the testnet copy the account without the paper shadow's P&L (which the book's equity includes, +$781 at the 02:11 reset), on the mainnet pilot the account uncapped (its book reads min(equity, cap), so a loss in money above the cap was not seen). Same thresholds (stack runners 25 % and 8 %, the mainnet pilot 10 % and 3 %), the account's own peak and day start in risk.json `real`, a trip confirmed on a second read 20 s later and held until cleared by hand. Clearing a trip (removing `tripped`, resetting `peak`) starts `real` afresh too. A withdrawal reads as a loss to it: reset risk.json after moving money out (the mainnet readiness list says so). The fast watch also fires the testnet copy's limit pass on the account's own drawdown or day loss against `real`, reading the same clearinghouses as the hourly pass (owned.json `dexes`); the mainnet loop's five-minute limit passes go through the same check.
- The mainnet loop tells the owner (phone and screen, once for each new state, again after it clears; state/mainnet/told.json) of a tripped limit, failed orders (venue skips aside), a flatten that left positions open, and a reduction due 2+ hourly passes.

The testnet copy only:
- Whole closes its thin books refuse are recorded (stuck_exits.json) and alerted from their second hour; with `state/testnet/EXIT_ESCALATE` (absent by default) a whole close may cross 3 %, then 4 %, then at most 5 % from the third failed hour (trims and openings stay at 0.9 %). The book-skip line names the band the order was really tried at.
- With `state/testnet/FUNDING_SHADOW` (absent by default) a real leg (never the HYPE hedge) paying the testnet's own funding at 0.1 %/h or more against it for two hourly prints moves to the paper shadow (the funding stop's own numbers). It is readmitted only after 24 hours, while that funding is under 0.05 %/h, and never in a pass that could not read the testnet's funding; on readmission its mark is removed.
- A leg the account closes so the shadow can carry it (no testnet book, an isolated-only market, FUNDING_SHADOW) is opened on the shadow at the next pass, which is forced for it (handoff.json). Dust under $10 left in a market with no testnet book no longer keeps that market on the account: the shadow carries the leg, the dust stays, and the runner sees the two as one position.
- Known limit, not changed (the testnet gear is 1 now): at gear above 1, balance_real cuts the larger side of the real legs to the size of the other after legs move to the shadow, and that cut is not carried onto the shadow, so the book's exposure on that side is smaller than its targets by the cut.
- stack_dyn's tilts wait for 28 scored days (CONF_DAYS 7 -> 28) and a share tilted on a shorter record glides back to its start: 8-12 days of annualised Sharpe (5 to 17) had pushed bayes_band and both chassis rules to the 1.5x cap. Stricter only.

The mainnet pilot shares the items in the first list. Its own differences: no paper shadow, no gear and no book reads before an order (a market order inside MAX_SLIPPAGE), so a refused close is a failed order (the cycle has not done its job, so the next hour trades again, and the loop alerts) and a part-filled close is due as above; nothing in the second list applies to it.

## 95. Evidence corrections (FOUNDRY audit 2026-11-18; operations, no new trial)

An audit of how the forward records are written found places where a record could read better than what happened. Each change below makes a record more truthful or more conservative. None changes a strategy's signals, a weight rule, or a verdict threshold. Every record is append-only, so no day already stored is rewritten: each correction applies to every day stored from now on, and the days stored before it stay as they were. A day dated before 2026-11-19 that had not yet been stored (a trade rule's day held back by an open trade, for instance) is stored under the corrected rules, funding included. Expected sign is the direction the change moves the record's figures. Tests: `tests/test_evidence_laneD.py` (each fails on the code before this section), plus the existing tests updated where they encoded the old behaviour.

1. **Funding on the estate trade rules** (`apex/tv_gold.py` simulate_superatr/daily, `apex/strat_lab.py` simulate/basket/_control, `apex/fund/estate_shadow.py` score/score_breadth/score_lab/funding_cut). `superatr_stop_1h`, `superatr_breadth` and the five `lab_*` rules (and so `lab_blend`) were charged trading costs only, while `bayes_band` and `ma50_trend` also paid Hyperliquid's hourly funding. Each trade now pays the settled hourly funding on what it held: a settlement at T is charged on the part of the position held just before T, from the same feeds (`_hl_funding`; PAXG's own funding is now fetched for the gold rule). Funding is booked with the trade on its entry day, as its cost already is. On 4-hour clocks, a stop or target hit inside a bar is charged the settlements inside that bar but not the one at its end. A trade whose held span runs past its coin's last settled funding, or whose coin has no funding at all, holds its entry day back. That day is not scored with zero funding. The estate also refreshes its own funding copy whenever the crypto book's feed (`data/live_hl`) is missing or its last settlement is more than 2 hours old, and reads whichever copy reaches later (`feed_stale`, `_hl_funding`). The random-entry controls pay funding the same way, so each verdict still compares like with like. Research backtests are unchanged: they pass no rates, so their funding is 0. Expected sign: negative for longs in positive-funding markets, which is most of the record; either sign per trade. Days stored later than before wherever funding lags.
2. **macro_shadow is append-only** (`apex/fund/macro_shadow.py` run/store). Each run used to rewrite the whole `daily.parquet`, re-scoring every past day with that run's venue snapshot (costs and funding rates). Days now go through `hl_shadow.save_daily`: only finished days (before today, and through the last day every live market has a price) are appended, and a stored day is never rewritten. A market whose last price is more than 2 days behind the newest market's has stopped. It no longer holds the record back (`score` already books it at 0 from its last price), and it is named in the summary (`stopped_markets`). Each appended day carries the snapshot it was scored with (column `venue_taken`), and that snapshot's costs and rates are logged once to `venue_used.jsonl`. Expected sign: none on average. A past day can no longer change.
3. **statarb waits for complete bars** (`apex/fund/statarb_shadow.py` score/tape_books, `apex/fund/xyz_shadow.py` refresh/complete_until). The statarb books scored a day as soon as the clock passed midnight. They now score only days before the last day `xyz_shadow.refresh` recorded every market as read (refresh.json `complete`, carried over from day to day). With no complete refresh recorded, nothing is scored. The tape books (`twin_tape`, `twin_maker`, `twin_tight`) also store a day only once every decision before the next midnight has been taken (the book's `last_t`). Before this, a trade closing between 23:50 and 24:00 was dropped, because its day had been appended before the trade closed. Expected sign: none. Days are stored later and none are lost.
4. **The ledger: unproven losses count, UNPROVEN, a pinned first line** (`apex/fund/ledger_verify.py` stats/verdict/board/replay/pin_genesis, `apex/fund/track_record.py`). Intervals not covered in time by a verified time-stamp used to drop out of every figure, so an unstamped loss vanished from drawdown and worst day (the auditor's case: an 8 % loss on an unstamped line gave a drawdown of 0 %). Now an unproven interval's loss counts in max drawdown and worst day, and its gain counts nowhere. Return, Sharpe and proven days stay proven-only. A book with more than 5 % of its intervals unproven gets the verdict `UNPROVEN`, after the drawdown and worst-day FAILED checks and before COLLECTING. `<ledger>/genesis.json` pins line 0's hash: it is written on the first verify that finds none, and a ledger whose line 0 differs from it fails, so the chain cannot be rebuilt from a new start. In plain terms: if `ledger.jsonl` is ever restarted without also removing `genesis.json`, the verifier fails and the ledger writer refuses to append (it appends only to a ledger that verifies). A deliberate restart needs `genesis.json` removed by hand, which is visible. Skipped: the optional tighter mark check against 1-minute candles. No 1-minute candles are kept locally, so the hourly check stands. The board prints proven-only drawdown and worst day, and on a separate line the figures with unproven losses that the rule is judged on. Expected sign: drawdown and worst day up (worse), verdicts down (stricter).
5. **A big cycle move is P&L unless an event says otherwise** (`apex/hl_scoreboard.py` runner_row/desk_resets/runner_lines, `apex/profit_lock.py` step/reset_between). Any cycle move over 10 % was dropped as a "transfer", so a real 10 %+ loss in one cycle left the runner's return and drawdown. The only explicit events that exist are the owner's testnet count resets in `state/app/desk.json` (`testnet_since`, `previous_resets`). Paper runners write none. A move is now left out only (a) up to a journal line that says it is a reset or transfer (`event` one of reset/transfer/deposit/withdrawal/refund, or a `reset`/`transfer` key: any size), or (b) on a testnet copy, when it is over 10 % across a recorded count reset. Every move left out is listed on the scoreboard. Every other move, however large, stays in. In plain terms: the scoreboard's runner rows now include past large moves that no event records as a reset, so a runner's shown return and drawdown can change for history already shown. This is display only: no stored record and no verdict reads these rows. The profit lock reads a reset only from stack_combo's journal, and names a large move it keeps. Expected sign: drawdowns up wherever a large real loss had been hidden.
6. **A coin whose data stops is exited going forward, with a penalty** (`apex/hl_edge.py` delist_mask/delist_gone/delist_penalty/xs_book, `apex/fund/hl_shadow.py` carry_weights/trend_weights/carry_score, `apex/hl_xyz.py` carry_weights/carry/weekend_fade, `apex/fund/xyz_shadow.py`). The weight on the day before a coin's data stopped was zeroed with hindsight and charged normal cost. In the forward records that day was already frozen, so the exit cost was never charged anywhere. Forward records (`delist_exit=True`: the default in hl_shadow, and passed by xyz_shadow for `xyz_carry`, `xyz_crowd`, `weekend_fade` and `weekend_nh`) now hold only on what is known that day. A held coin whose data stops is closed on the first day without data, at its last price, at that day's cost plus a delisting penalty equal to the slippage model's maximum (6 bp on the crypto list, `DELIST_PENALTY_BP`; 8 bp on builder markets, `XYZ_DELIST_PENALTY_BP`). A stop counts only once it is confirmed: the coin is off the venue's list (`refresh_carry`'s `listed`), or it has had no price for 2 trailing rows (`DELIST_CONFIRM_ROWS`). A single missing newest price of a listed held coin looks like a failed fetch, so it holds the day back as before (`delist_pending`: hl_shadow raises and the day waits). For the weekend fade, a market with no exit bar has stopped only when the newest bar of any market is at least 6 hours past the exit (`STOP_CONFIRM_H`) or the market is delisted in universe.json. Otherwise that weekend waits for a later run. No frozen day is touched. Backtests keep the hindsight path (`delist_exit=False`, passed explicitly by hl_hold and hl_plus), and research can turn the conservative path on with the same flag. Expected sign: negative, by the penalty and the exit cost, on the days a held coin stops.
7. **The allocator** (`apex/live/dynamic.py` decide/verdicts/VERDICT_NAMES/STALE_DAYS). (a) A sleeve whose scorer last ran more than 3 days ago is stale (the scorer's summary `ran`, else the record file's modification time). Staleness is measured on the scorer, not on the last stored day, so a trade rule holding a position for days is not counted as stale. A stale sleeve's share glides back to its starting share at the usual step, never up, and a stale sleeve is not admitted. (b) FAILED verdicts were never found for three sleeves, because the scorers name them differently. ML is hl_shadow's `xs_ml_net`. Macro is the top-level verdict of `macro_shadow/summary.json`, now read. In plain terms: `xs_ml_net`'s own rule (verdict_turbo) can now cut the ML sleeve. When it reads FAILED, the ML sleeve goes to 0 for 28 days, as section 77's cut intends, which it could not do before. For trend, no scorer writes a verdict today (`trend`/`ts_trend` are read if one ever is), so only its 10 % drawdown cut applies to it. That is a gap for the owner to decide on, not a verdict invented here. (c) The carry lever steps up only when both `hl_core` and `core_turbo_30` have at least 28 scored days. Until then an up-step is held, and a down-step is taken as before. Expected sign: shares and the lever down or held, never up.
8. **Low.** The trial count has one source, `apex/trials.py` (REGISTRY_TRIALS = 256, section 93's latest). `hl_edge.FIRM_TRIALS` (was 252), `statarb.TRIALS` (247), `twin_tape.TRIALS` (252) and `perp_book.FIRM_TRIALS` (33) read it, and a test holds it equal to the registry's latest count. A deflated Sharpe computed from now on is deflated by every trial so far. Expected sign: DSR down. Composite books (`full_stack_u`, `full_stack_u30`, `full_stack_max`, and the fade composites `fade_*`, `full_stack`, `stack_guard`, `full_stack_<core>`) hold a day back while a started component lags (`xyz_shadow.held_back`) instead of reading the missing day as 0. The fade composites wait until the builder bars are complete (`complete_until`) and the weekend fade was scored that run. A component that has not started still adds nothing, as before. A component more than 5 days behind the newest has stopped (`STOP_DAYS`). It no longer holds the composite back: it adds 0 from its last day, and it is named in xyz_summary.json `stopped_components` and on the health page (hl_status). The fade composites treat the weekend fade the same way once it has had no complete scoring for 5 days (`fade_until`, `weekend_fade_ok.json`). Expected sign: none. Days are stored later and are no longer frozen with a missing part.

**Amendment, the same day: market data (FOUNDRY lane F audit).** Each change below makes a stored day rest on complete, sane data. No signal, weight rule or threshold changes. Tests: `tests/test_market_data_laneF.py`.
- **F-1** (`xyz_shadow.bars_complete_until`, used in `xyz_shadow.score` and `statarb_shadow.score`). A builder-market day is scored and appended only once its last 4-hour bar (20:00) is on disk for every leg that has not stopped. A leg is stopped when its last bar is more than 2 days behind the newest. This applies on top of the refresh.json `complete` gate above. Before, a day scored while its last bars were missing was frozen at the wrong value; the auditor found 4 of 10 such days. The weekend fade's Monday row now waits for Monday's last bar.
- **F-7** (`xyz_shadow.refresh`, `stored_from`). Each file is topped up from its own last stored row, not from 5 days ago, so an outage longer than 5 days leaves no hole.
- **F-3** (`apex/fsutil.py` write_parquet/write_csv/read_parquet_or_aside/read_parquet_safe). The cache writers in `estate_shadow`, `crypto_book.HyperliquidFeed`, `hl_shadow._merge` and `macro_shadow` write a uniquely named temporary file and replace it in one step, so another process never reads a half-written file. A writer that finds its own cache unreadable moves it aside (`<name>.bad-<time>`) and fetches again, instead of raising every hour. Readers in other processes skip one unreadable coin with a note: the estate extras, `lab_positions`, `desk.analyst.load_cached_panel` and the crypto book's funding read. One coin's fault, in a read or in a computation, now leaves that coin out, not the sleeve, in `bayes_band_extras`, `chassis_extras`, `lab_positions` and `HyperliquidFeed.panel`. `dynamic.sleeve_legs` keeps its per-sleeve guard; the per-coin guard now sits in the functions it calls.
- **F-8** (`macro_shadow.refresh_etfs`, `load_live_panel`, `session_closed`). The live ETF copy is topped up from itself. A failed or empty yfinance answer keeps the closes already stored (before, it silently reverted the copy to the research file), and the ticker is named (`etf_failed`, `etf_lag`). A row for a US session still trading (New York, before 16:15) is not stored. `run` cuts the panel to the date every ETF has, the date `refresh_etfs` returns, so `factors.load_panel`'s forward fill cannot pass a lagging close off as current.
- **F-11** (`hl_xyz.fade_from_prices`). Live mids for the weekend fade pass `crypto_book.sanitize_mids` (finite, positive, within 20 % of the market's last closed 4-hour bar before entry). A bad mid opens no leg, and it is named in the fade's saved targets and in the pass note.
- **F-12** (`macro_shadow.live_snapshot`). Forward scoring reads the venue once a UTC day (growth mode, fees, half spreads from impact prices, volume and open interest, and carry from the last 30 days' settled funding) and keeps it as `state/fund/macro_shadow/venue/<day>.json`. Before, it used the research-time snapshot. Each stored day's `venue_taken` names the snapshot it was scored with. If a read fails, the latest stored day's snapshot is used, else the research one, and the summary's `venue` says which.
- **Low.** `twin_tape`: a recorded hour whose bbo does not run from within 5 minutes of its start to within 5 minutes of its end is not cached as complete, and a cache older than its source is read again. `estate_shadow`: a gap of more than 2 h in the PAXG 5-minute bars, after the gold rule's start and within the 17 days the venue still serves, is fetched again and holds the gold record until filled; an older gap, which no fetch can fill, is noted as before. `hl_shadow`: before a Binance premium file is used for a coin, the mapped symbol's daily close must be within 0.8x to 1.25x of Hyperliquid's (`same_market`); a mismatch leaves that coin's premium out and is named (`binance_symbol_mismatch`), and an unreadable close counts as unknown, not as a mismatch.

**Review of the amendment, the same day.** Applied on fix/laneD; tests are in `tests/test_market_data_laneF.py`.
- **Crypto book.** A held coin whose bars or funding could not be read this hour is held exactly as it is (`rebalance(hold=)`); before, it dropped out of the panel, got a target of 0, was closed, and was bought back an hour later. Nothing trades unless the panel itself covers at least `MIN_COVERAGE` of the coins: coins whose read failed count against it, delisted coins do not.
- **Macro.** No day is stored after the next business day following the last ETF close every ticker has. `etf_failed`, `etf_lag` and `stopped_markets` are health lines in hl_status.
- **Allocator staleness.** The summary's `ran` counts only when that sleeve's own entry carries no error (the rule's `error`, `ml_error` or `multi_error` for ML and trend, `book_errors`). Otherwise staleness is measured from the record's last stored day. The record file's modification time is no longer used: every run rewrites it.
- **`fsutil.read_parquet_or_aside`.** A file is moved aside only after a parse error (ValueError, which includes pyarrow's ArrowInvalid) on a second read. An OSError, such as a file held by another process, is raised: that pass skips the file and writes nothing. If the move aside fails, the error is raised, so a good file is never overwritten. `write_parquet` and `write_csv` fsync the temporary file before replacing, and fsync its folder. These helpers are one block, apart from the JSON helpers of another branch.
- **Estate extras and `lab_positions`.** When every coin read raises, the fault is raised again, so `sleeve_legs` names it instead of reporting a flat book. `lab_positions` notes the coins that raised. A sleeve with a share whose legs could not be built is written to `state/fund/dynamic/empty_sleeves.json`, and hl_status shows it as a health line.
- **Bar gate.** F-1's check reads only markets a book can trade: trailing median daily volume at least 1e5, the lowest floor any builder book uses.
- **Builder readers.** `hl_xyz.load`, `xyz_shadow._merge`/`stored_from` and hl_shadow's premium and funding caches move an unparseable file aside and note it. `xyz_shadow.refresh` then fetches that market whole again the same day. Scoring stores nothing in a run that met an unreadable market file.
- **Low.** The Binance identity check is cached per coin for a week (`premium/identity.json`); an unknown answer is not cached. The stopped-component alert fires once per builder scoring, about daily, and is a plain status line between scorings.

Known limits, not changed here: `bayes_band` and `ma50_trend` still treat a coin with no funding file at all as paying none, because `final_from` sees no funding end for it; the trade rules above now hold such a day back. `night_fade` keeps its hindsight exit rule in the forward record, since it was not in the audit's list.

## 96. The testnet copy goes back to stack_max (owner's decision, 2026-11-19; operations, no new trial)

The owner asked to run what was running when the account made its profit. Until 2026-11-16 the testnet copy followed stack_max (section 77's
eight parts: carry and unlocks netted, the HYPE hedge, the weekend fade, trend, ML, macro, bayes_band). stack_combo (section 80) added the two
chassis rules, superatr_stop_1h, superatr_breadth and lab_bayesian_trend at about 0.12 each, the daily allocator and a 1.5x carry dial. From
2026-11-16 to 2026-11-18 those five additions' own forward records were flat or losing (chassis -0.56 % and -0.37 %, superatr_stop_1h -0.77 %,
superatr_breadth and lab_bayesian_trend 0 %), about -0.2 % of the book at their shares; over the same days the stack_max paper runner made
+0.51 % and stack_combo +0.62 %, a difference inside noise. Told plainly to the owner: the profitable stretch (2026-11-05 to 11-14) was the
carry regime, not the stack; every carry book has been near flat since 11-15, and the testnet's loss since the reset is mostly the testnet's own
funding ($2,036 paid; mainnet's rates would have paid about +$23). Decision: state/testnet/runner.txt = stack_max from 2026-11-19 05:4x UTC
(control testnet.runner, audited). stack_combo and every other runner keep running on paper, so the comparison continues. The mainnet pilot is
still configured on stack_combo's shares (mainnet.DEFAULTS["runner"]); moving it to stack_max needs a code change and the owner's go when he
arms it. The performance count (reset of 2026-11-18 02:11 UTC) is not reset.

Amendment, same day (the owner: "make sure stack_max has not cut anything useful from stack_combo"). Checked part by part, 2026-11-16 to 11-18,
each part's own forward record: the five trend rules stack_combo added were flat or losing (above); the one part of stack_combo that earned is
its carry lever, which runs the carry-and-unlock leg at half fixed 1x and half governed by core_turbo_30's record (1.5x now; core_turbo_30 is
the best forward book, +9.1 % since 11-05, +0.18 % since 11-16). stack_max now carries that lever (stack_exec._max_carry, the same
dynamic.combo_carry, throttled by stack_max's own drawdown). stack_max_1k keeps the plain 1x carry, so the twin comparison stays. Not added: books
that look good on paper but failed their research tests (overnight, xyz_crowd, night_fade) or are variants of the carry already held.

## Operations, no section: the server path and three fixes

- `apex/singleton.py`: `NAMES` gains `mainnet` (and `quiet_alert`, `fullrate`, `twin_exec`). Before this, `python -m apex.live.mainnet --loop` raised "unknown loop 'mainnet'" at its first line: the armed loop could not have started.
- `deploy/`: four compose services behind profiles (mainnet, app, twin, fullrate), all off by default; the default five are unchanged. The mainnet service reads the agent key only from an env file on the server and starts through `deploy/mainnet_start.py`. No server rented, no key placed, nothing armed, no image ever built.
- ARMED records the machine that armed; a loop or signer on another machine does nothing with it. The key step accepts a server's checked env-file key for this wallet on this machine.
- The server tick (`scripts/hl_tick.py`) gains the steps the PC tick has (stack_best, stack_dyn, stack_combo and their limits, the quiet-loop backstop, the profit lock, the latency line).

Amendment 2026-11-18 (84, 85, 87; operations, the Control Center and the testnet loop's flags). Owner, after the flatten and reset of 02:11:30 UTC: "all time starts from today along with 24 hr and 7 days"; "the open P&L ... data are mismatched"; "the testnet balance should really add these [simulated] figures to the dashboard so we are tracking what it would actually be like when we are live on mainnet"; "I still feel there are errors across the app". A three-way audit of the app (accounting, screens, server and health) and two reviews of the fixes preceded this. Nothing here changes a signal, weight, limit or order size.
- **Everything on the desk counts from the reset.** Every period (24 h, 2 d, 7 d, all time), the closed-positions table and its win rate, the trade feed, fills, fees, funding, activity, execution figures and P&L by market start at the reset; a position held across it counts from its mark then (`upnl`), with the exchange's own figure from the original entry shown beside it. Realized now includes partial closes, so realized + open P&L = total. The total is equity - baseline - money moved in or out since the reset; it is shown as "–" with the reason, never as a number, when a read it depends on failed. A failed balance read no longer produces (and logs) a wrong equity. Drawdown's peak starts at the reset balance plus money moved. This reverses the 84 amendment's "24 hours, 7 days and all time remain as views".
- **The full stack view.** The desk can show the account plus the legs the testnet cannot hold, carried beside it in simulation at mainnet prices (default view; "Account only" is one tap away and remembered per device). The simulated part includes BOTH legs of the HYPE hedge: the engine note's "+$4,997 to date" was the perp side alone; with the spot side (-$4,310.88 at 03:20 UTC) it was +$686.55. Simulated legs are marked at mainnet mids read when the page is built (old marks are labelled with their time and never logged into the curve), scaled by the gear when it has not changed since the reset (the view refuses, with the reason, when it has). Beside it: the paper runner stack_combo's return since the reset, "paper at mainnet prices", which is what the mainnet pilot would trade except the HYPE hedge and the isolated-only builder markets. The full stack is a model: real fills where the testnet can fill, simulated fills elsewhere. It is not the real account and Go live never shows it.
- **Reset control.** Testnet → "Reset the performance count" (owner only, typed RESET TESTNET): reads the account and writes state/app/desk.json in one atomic replace (balance, positions at their marks, the simulated legs' value, the gear), keeping the previous reset. It closes nothing and changes no trading state. Resets stop being hand edits.
- **Silent failures.** Phone and screen alerts are both tried every time (an outage used to stop the screen alert too); the testnet copy alerts when it has not completed an ok pass for 3 hours; a failed hourly step is reported until it next succeeds; one malformed summary file no longer blanks the health page; the app logs its own errors once each and /api/ping says when it started, its build, and whether newer code is on disk (the page shows a banner telling the owner to stop and start the app); evidence backup, pending RESTART/FORCE/gear_target flags, HALT or FLATTEN under a testnet folder and an unset heartbeat are health lines. View-only links can no longer read logs, the audit, the raw account or exports.
- **The testnet loop's flags (stricter, no trading change).** state/testnet/FORCE is removed only after a pass that ran its cycle: a pass that fell back to paper during an outage used to consume it without trading. The gear glide steps only after an ok pass at the current gear: during the outage of 2026-11-17 it kept stepping, so the first good pass would have taken the whole jump. testnet_status.json carries last_ok. `python -m apex.singleton held` exits 2 when it cannot tell, and keepalive then starts nothing for that loop instead of a possible second copy.

## 97. Flow-gated market making: `flow_mm` (cluster 265, registered 2026-11-19 before any result)

The owner sent a video ("How to build a HFT trading bot with Jev", raycfu): summarise the live feed into a small snapshot (buyer share,
trend, depth within 1 %, spread, the gap to another venue), ask a hosted model whether the incoming flow is informed, then quote with
Avellaneda-Stoikov, check the account's limits and cancel or post. The model's claimed speed (70 to 500 ms) and its calibration are the
vendor's; the video shows no trading result. What can be tested here is the idea underneath: can a gate on informed flow turn resting
quotes, which reports/maker_exec_251 and section 31 found lose to adverse selection at the base maker fee, into a gain?

Code: `apex/flow_mm.py` (tests: tests/test_flow_mm.py, which plant a gate in synthetic tape and find it, and find none where none is).
- Coins, fixed now: BTC, ETH, SOL, HYPE, XRP, DOGE, SUI, BNB, AVAX, LINK. Every recorded day.
- Every 5 s a decision; the snapshot uses the tape up to then only. The model: ridge on the eight snapshot readings predicting the mid's
  move over the next 30 s, each coin refitted each day on its earlier days; a coin's first three days train only.
- Quotes: Avellaneda-Stoikov with apex/micro/mm.py's form, gamma 0.1, kappa 1.5, tau 60 s, $1,000 a side, at most 5 orders of inventory.
  Fills as the module's docstring says (better than the touch: first in line; at the touch: last in line; behind it: through only).
  Maker fee 1.5 bp on every fill, no rebate; flat at each day's end across the spread at 4.5 bp.
- Variants: `as` (plain), `gate` (pulls the side a predicted move beyond the training days' 80th percentile of |prediction| would run
  over), `random` (pulls sides at random at the gate's rate: the control), `skew` (moves the reservation by the prediction).
- Bar, on the first two thirds of the scored days (development): `gate` makes money after fees in total, with t of 2 or more over
  coin-days; it beats `random` paired by coin-day with t of 2 or more; and its fills' 30-second markout is at least 0.5 bp better than
  `as`'s. Only then is the last third opened, and it must make money too. Passing earns a paper book, not orders.
- Limits stated now: the tape has 1-second quotes and 10-second books, so nothing here can speak to the video's 100 ms; queue position
  is assumed, not known; the PC's network drops (four on 2026-11-19) would stop any live quoting. A hosted LLM in place of the ridge
  would be a second test, run only if this one shows the gate matters.
- One cluster: the firm-wide count rises by one when it runs.

## 98. The formulaic factor libraries of Vibe-Trading on the Binance perp universe: `factor_zoo` (cluster 266, registered 2026-11-19, before any of it ran)

The owner asked what is worth taking from two repositories that circulate as "free quant desks":
- **Fincept-Corporation/FinceptTerminal** (AGPL-3.0): a C++/Qt desktop research terminal (news, equities, economics, a node editor),
  whose bundled strategies are QuantConnect LEAN examples for equities and options. Nothing in it is a crypto signal or something
  APEX's execution lacks, and its licence would bind anything copied from it. Nothing taken.
- **HKUDS/Vibe-Trading** (MIT): an LLM agent that writes and backtests strategies across markets, with live-trading guards. Its guards
  (reduce-only flattens, a daily order count, a persisted halt, reconcile before trading) match what apex/live/mainnet.py and
  order_gate.py already do. One it has and APEX has not: a mandate that expires and must be re-granted; left for the owner (arming
  expiring is a change to how he arms, not to trading). What it has that APEX has never tested: its factor libraries, 458 formulas
  (Kakushadze's 101 Formulaic Alphas, Guotai Junan's 191, Microsoft Qlib's Alpha158, academic price proxies). Vendored, with their
  licences, at apex/vendor/vibe_zoo (formulas and operators only; apex/factor_zoo.py refuses any file importing more than numpy,
  pandas, math and those operators, and a test checks every file).

Test: `apex/factor_zoo.py` (tests/test_factor_zoo.py). Data: daily open, high, low, close and volume of every Binance USD-M perp ever
listed (`apex/data/perp_ohlcv.py`, data/universe_ohlcv), funding from data/universe.
- Every formula this data can feed (438 of 458; the 19 needing a sector and one needing fundamentals are skipped) is a cross-sectional
  signal through cluster 57's book: the 50 most traded perps, top third long and bottom third short, same count each side,
  inverse-volatility, rebalanced every `decay_horizon` days its own metadata declares (1 to 20), costs and funding as cluster 57, at
  10 % volatility. Development 2022-03 to 2024-12; holdout 2025-01 to 2026-09, locked.
- Development bar: Sharpe above 0.75; one day late and at double cost both above 0; random signals through the same book at the same
  rebalance average 0 or below; and report()'s gates, with the deflated Sharpe at the firm's trial count plus all 438. Only a formula
  passing all of that opens its holdout, once (reports/factor_zoo_holdouts_opened.txt), where it needs Sharpe above 0.5, late and
  double cost above 0. A survivor would then need its correlation to the running sleeves measured before a paper book is proposed.
- On synthetic noise in this setup (60 coins, 2022 to 2025): the best of 436 formulas reached Sharpe 1.54 in development and none
  passed the bar; that is the size of the luck the deflated Sharpe has to remove.
- One cluster: the firm-wide count rises by one when it runs, as for every cluster with several readings; inside it, each formula's deflated
  Sharpe is computed at the firm's count plus all 438, which is the stricter reading.

## 99. Five explainer videos: what each teaches, what was already tested, and three new clusters (267 to 269, registered 2026-11-19 before any of them ran)

The owner sent five explainer videos and asked for each to be built and tested, for their parts to be combined where they might find an
edge, and for anything that checks out to go into the stack. What each teaches, read against the estate first:

| Video | What it teaches | Already in the estate | New here |
|---|---|---|---|
| Positioning (CFTC Commitments of Traders, prime-brokerage books) | Price lags; who holds what leads. Crowded trades and forced sellers | All failed: `cot_pressure` (181, the CFTC report on commodity stand-ins), Binance's long/short ratios, open interest and taker flow (`positioning.py`: oi_crowd, ls_contra, top_follow, taker_mom, flush_follow), `smart_gap` (84), HLP's book (`hlp_follow`, `hlp_fade`), `oi_div` (242), the liquidation-cascade fade (244, failed its holdout) | Positioning as a condition on another rule: `move_fade_crowd` below. Prime-brokerage books are private; nothing public stands in for them on this venue beyond what failed |
| A day as a market maker | Stop picking direction; expected daily move = implied volatility / 16; levels at 1.5 to 2 sd; provide liquidity there | Not tested as taught. The weekend fade (running) fades thin moves at the weekly scale | Cluster 267, `move_fade` |
| Volume, delta, time profiles | Line up a thin zone (low volume), single prints (little time) and a delta outlier: the level price rejects on return | `vp_absorption` (210) at the point of control failed: before cost the side was a coin flip | Cluster 268, `lvn_reject` (the thin zone, not the busiest price); and as a condition: `move_fade_lvn` |
| Alternative data (cars from space, oil tanks, weather) | See the numbers before they are numbers | Token unlocks (pass, running), stablecoin supply and chain flows (failed, 157) | Cluster 269, `hl_inflow`: the dollars parked on Hyperliquid itself |
| Statistical arbitrage | Hedge ratio, spread z-score, in at 2, out at 0 | `pairs_arb` (245), `xa_pairs` and `xa_pairs_gated` (254, 255), the twin gaps (75): all failed after cost. The video's own run is on simulated, cointegrated-by-construction prices with no trading costs | Nothing new: the rule as taught is what 245 and 254 tested |

Combinations registered (the owner: "use each strategy's elements in different combinations"): positioning gating the dealer fade, and
the volume profile's thin zone gating it. Others were weighed and not registered: the dealer levels as targets for the trend sleeves would
change running strategies, which needs its own test and the owner's go; flow_mm's informed-flow model gating the fade waits for 97's result.

**Cluster 267: `move_fade`** (`apex/move_fade.py`; tests/test_video_concepts.py). Three readings, rules in the module's docstring: the
dealer's fade at the open plus or minus 1.5 expected daily deviations (implied volatility over the square root of 365 for BTC and ETH,
30-day realised for the other eight of data/m1's ten coins), maker in, out at the open, a stop 1.5 deviations further, or the day's close;
`move_fade_crowd` only when Binance's all-account long/short ratio leans the move's way (z above 1 or below -1); `move_fade_lvn` only at a
thin zone of the last three days' profile. Development 2024-01-02 to 2025-12-31; the 2026 minutes (never opened: 210 failed) are the
holdout. Gates per reading: Sharpe above 0.75, positive a minute late as a taker and at double cost, 100 trades or more, above the mean
plus 2 sd of 20 coin-flip-side controls on the same days.

**Cluster 268: `lvn_reject`** (`apex/lvn_reject.py`). Zones rebuilt daily from the last three days: adjacent bins under a fifth of the
average bin's dollars, covered by at most two 30-minute periods, between busier bins, crossed with taker imbalance of 0.3 or more. The first
return into a zone the same day fills a resting order at its edge in the crossing side's direction; stop the zone's width plus 2 bp (at
least 10 bp), target 2R, out at 24 hours. Same periods and gates as 267.

**Cluster 269: `hl_inflow`** (`apex/hl_inflow.py`). Hyperliquid's daily total value locked (DefiLlama), its 7-day log change z-scored over
90 days, a day late. `inflow_majors`: long BTC, ETH and SOL after a positive reading, flat otherwise, at 10 % vol, against the basket
always held and random timings. `inflow_carry`: the running carry sleeve at 1.5x after a positive reading and 0.5x after a negative one,
read as the overlay on the sleeve at 1x. Development 2023-09-01 to 2025-06-30, holdout 2025-07-01 to 2026-10-31. Gates as above.

What "goes into the stack" means if one passes: its holdout first, then a paper book scored forward like every other part; the dynamic
stack admits a part on its own forward record (28 days, Sharpe 1 or more, under 5 % drawdown) and stack_combo's half of it follows. Nothing
is added to stack_max, the testnet copy or the mainnet pilot's shares by a backtest alone.

Run order (the Control Center's research queue, apex/research_jobs.py): flow_mm, move_fade, lvn_reject, hl_inflow, then the daily bars and
factor_zoo. Three clusters: the firm-wide count rises by one for each when it runs.

## 100. Every venue, the hedged funding gap, CFD trend and per-market tuning (clusters 270 and 271, registered 2026-11-19 before running)

The owner: test the ideas on Binance, Bybit, OKX and IC Markets' CFDs as well, cross-asset and cross-venue; tune per market where markets
differ; find which strategies move together. Data added (`apex/venues.py`, research queue): Bybit's and OKX's USDT perps listed today
(daily bars and funding; OKX serves about three months of funding), and the daily bars and cost settings of every forex, metal, index and
energy symbol the PC's MetaTrader 5 terminal serves (read only; nothing in research calls an order function). Today's listings carry
survivorship that Binance's archive does not, so venues are compared on the coins they share.

**Cluster 270: `cross_venue`** (`apex/cross_venue.py`, rules in its docstring).
- `replication`: cluster 57's three daily sleeves on Binance, Bybit and OKX, on the coins all three list, each venue's own fee. A table and
  a correlation matrix, never a gate: a rule that failed on one venue is not given a second chance on another.
- `funding_gap`: the hedged cross-venue carry, new: per coin, short the venue whose last-7-day funding is higher and long the other, equal
  dollars, Mondays, only when the gap is at least twice the four legs' round trip. Pairs Binance-Bybit, Binance-Hyperliquid,
  Bybit-Hyperliquid. Earns the gap, pays the basis and the costs. Section 38's `venue_spread` was the unhedged, one-legged form.
- `cfd_trend`: `ts_trend`'s rule on the terminal's CFDs, inverse volatility at 10 %, the symbol's median spread plus 0.7 bp, 3 % a year of
  gross for financing (estimated: swap history is not served). Development 2015 to 2022, holdout 2023 on.
- Gates for `funding_gap` and `cfd_trend`: Sharpe above 0.75, positive a day late and at double cost, above 20 random-sign controls' mean
  plus 2 sd, deflated Sharpe above 0.90 at the firm's count. Crypto development 2022-06 to 2024-12, holdout 2025-01 to 2026-10.
- Also reported: the correlation of the new streams with Binance's three sleeves.
- Also measured, no trial: `routing_gain`, the running carry's legs each held on the venue (Binance, Bybit, Hyperliquid) whose last
  week's funding was best for its side, against Binance alone, before the cost of moving a leg. A cost saving to the running sleeve if it
  holds after costs; acting on it is a change to how the stack trades and comes back to the owner.

**Cluster 271: `per_market`** (`apex/per_market.py`). Does choosing trend's lookbacks per market help out of sample? Each year, per market
the best of three lookback sets over its previous two years, against the best single set pooled over all markets and against the running
(20, 60, 120), scored on the next year, on Binance's 50 most traded perps and on the CFDs. Gate: per-market beats both, paired over
market-years, with t of 2 or more. Failing, no running rule is tuned per market; passing, tuning a running sleeve is still its own test and
the owner's go.

Run order: venues_bybit, venues_okx, venues_mt5, cross_venue, per_market. Two clusters; the count rises by one for each when it runs.

## 101. Arbitrage and speed, where they can pay here: `venue_twins` and `leadlag_mm` (clusters 272 and 273, registered 2026-11-19 before any of their data existed)

The owner: "HFT and arbitrage are profitable, and so is scalping: make it work." What the estate already shows: the same asset listed twice
on Hyperliquid is the one family that has made money each time it was looked at (section 75: `twin_tight` 19 of 20 trades won, scored
forward on paper since 2026-11-16), while every minute-scale directional rule met the cost wall (13 bp of taker round trip against a few bp
of follow-through), and resting at the touch at the base maker fee lost to adverse selection. So the build goes where the costs are low or
the information is real: the same asset across venues, and Binance's faster price as the warning for resting quotes on Hyperliquid.
Data: `apex.fullrate` switched on today (state/fullrate/RUN, owner's direction), recording every best bid and offer and trade on both venues
for the six crypto perps and 21 assets listed both as Hyperliquid builder perps (xyz) and as Binance USD-M TradFi perps (gold, silver,
platinum, WTI, Brent, copper, natural gas, TSLA, NVDA, AAPL, MSFT, GOOGL, AMZN, META, COIN, MSTR, HOOD, PLTR, INTC, TSM, CRCL); 3 GB a day
at most, 10 days kept (state/fullrate/config.json).

**Cluster 272: `venue_twins`.** `twin_tight`'s rule, unchanged, across venues: the gap between the Hyperliquid builder perp and the Binance
TradFi perp of the same asset, measured against its own trailing 24-hour median (funding keeps a standing basis), in at 0.30 %, out at
0.10 %, both legs at the touch as takers; costs each venue's own fee as the account pays it (the builder market's fee from the venue's
answer, growth mode included; Binance's base taker until its TradFi fee is read from the account) plus the half-spreads crossed. Scored
forward on paper from the first full recorded day, CANDIDATE at 12 weeks on section 72's rule (net gain, Sharpe above 0.5, no 10 %
drawdown); a first read at 10 days is information only.

**Cluster 273: `leadlag_mm`.** Two-sided quotes at Hyperliquid's touch on the six crypto perps, pulled on the side Binance's mid has
moved through by 2 bp or more in the last 250 ms (the faster venue's move as the informed-flow warning, the video of section 97 with its
gate taken from the market rather than a model); fills by queue as `flow_mm`; marked 1, 10 and 60 s on. Read at two reaction delays:
130 ms (this PC, measured 2026-11-17) and 10 ms (a Tokyo server, where both venues' engines are). Controls: the same quotes never pulled,
and pulled at random at the same rate. Pass: net positive at the base maker fee (1.5 bp) at 10 ms over at least 7 recorded days, above
both controls with t of 2 or more. Reported beside it: the same at 0 bp (the volume tier from $500M a fortnight) and with HYPE-staking
discounts, so the fee a pass needs is known. A pass at 10 ms only is a case for the server, not for trading from Bali.

Two clusters; the count rises by one for each when it is first read.

## 102. Market making where the fee is a tenth: `xyz_mm` (cluster 274, registered 2026-11-19 before running)

Section 97's question on the markets where it can pay. Hyperliquid's builder markets (xyz: stocks, indices, metals, energy) in growth mode
charge about 0.3 bp to rest and 0.9 bp to cross (a tenth of the doubled builder fee; apex/hl_xyz.py), against 1.5 and 4.5 on the crypto
majors, and they have few makers and wider spreads. `apex/xyz_mm.py` runs `flow_mm` unchanged (snapshot, ridge gate refitted daily on
earlier days, Avellaneda-Stoikov quotes, fills by queue, the plain, gated, random and skew variants, the same bar: the gate makes money with
t of 2 or more, beats random paired with t of 2 or more, and improves the 30-second markout by 0.5 bp over plain; then the locked last
third) on every growth-mode xyz market the tape holds on 10 days or more, at 0.3 / 0.9 bp. Reported beside it at the standard 3 / 9 bp, the
stress of growth mode ending. Combination taken from section 101: when the full-rate recording has Binance's TradFi quotes, the same
quotes pulled on Binance's move is `leadlag_mm`'s reading on these markets, read under that cluster. One cluster.

**Result (2026-11-20 00:40, reports/research/xyz_mm_20261120T004053Z.log): fails; no paper book, nothing runs; holdout not opened.**
74 growth-mode markets, 12 days (8 development), 584 market-days. At growth-mode fees every variant loses on the development days:
gated -1.73 bp per dollar quoted (t -31.9, 402k fills), plain -1.79, random -1.80, skew -1.78. The gate beats random (paired t 7.3) but
only by losing less; the 30-second markout is about -1.9 bp for all four, so fills are picked off by about twice the 0.3 bp the fee saves.
At standard fees the loss is about -4.5 bp per dollar. Every one of the 74 markets loses. The model's mean IC is 0.023. Reading: the cheap fee
was not the missing piece; quotes on these books are adversely selected. Section 103 (`oracle_lead`) is the test of whether the oracle can
be the faster signal that pulls them, and runs once it has 10 recorded days.

## 103. Does a builder market lag its own oracle? `oracle_lead` (cluster 275, registered 2026-11-19 before its data exists)

The faster market that cluster 273 needs from Binance, found on Hyperliquid itself. A builder market's deployer publishes an oracle that
follows the real stock, index or commodity every few seconds, and the thin book may follow it late. If it does, a taker at growth-mode
fees (0.9 bp) can scalp the gap, and section 102's quotes can be pulled on the oracle's move, with nothing from Binance, whose live feed
this PC cannot reach. The recorder kept the oracle once a minute (data/hl/tape/ctx), too coarse; from 2026-11-19 `apex/fullrate.py`
records every oracle update on the builder markets it follows.

**Rule (`apex/oracle_lead.py`).** At each oracle change, g = oracle / mid - 1 in bp, mid from the last quote (no older than 5 s). Trade
when |g| is at least half the spread + 0.9 bp + 1 bp, on g's side, one position per market. Filled at the first quote after the moment
plus the latency, at the ask to buy and the bid to sell, out 30 s later the same way. Fees 0.9 bp a side, also 1.8 and 9 bp; latency 130 ms
(this PC) and 10 ms (a Tokyo server). Control: the same moments with random sides, 50 draws. **Bar** on the first two thirds of days, at
130 ms and 0.9 bp: mean net per trade above zero with t of 2 or more over days, beats the random side with paired t of 2 or more, and still
makes money at 1.8 bp. Then the locked last third. At least 10 recorded days. Reported, never gates: the mid's move over 3 to 60 s against
g, the US-hours split, the 10 ms and 9 bp readings, and each market. Combination: if it passes, the oracle gap becomes the gate of
section 102's quotes, read under cluster 274's registration as a variant before any of its holdout is opened. One cluster.

## 104. The same stock on two builder dexes, at real quotes: `dex_twins` (cluster 276, registered 2026-11-19 before its data was recorded)

The owner: arbitrage pays; find more of it. Section 75's twins are the one family that has paid on real prices. 21 names on the xyz dex
are also listed on io (growth mode, same fees) or para (standard fees): NVDA, AAPL, META, INTC, CRCL, SNDK, NBIS, EWY, DRAM, SKHX on io;
AVGO, CRWD, SMH, IREN, AAOI, UNITREE, TTWO, GLW, LRCX, NET, RDDT on para. Each listing has its own deployer, oracle and book. Cluster 65
(`dex_gap`) read them on 4-hour bars at the backtest's assumed costs, which section 75 showed were several times too high, and lost. The
main recorder tapes only xyz, so from 12:24 UTC today the full-rate recorder keeps every quote and trade of all 37 listings involved
(state/fullrate/config.json; 64 markets, Hyperliquid only for these). `apex/dex_twins.py` converts them into the tape's layout and runs
`apex.twin_tape.evaluate` unchanged on the 21 to 23 cross-dex pairs: `twin_tape` (1 % / 0.25 %, taker) for reference and `twin_tight`
(0.30 % / 0.10 %, resting, crossing after 5 minutes), section 75's baseline, sizing, fees by each listing's mode, funding, readings 5
minutes late and at double cost, and 30 random-side controls. No book is recorded for these, so a taker fills at the touch. Read as section
75 (promising: Sharpe above 0.75, positive late and at double cost, above the controls, 10 closed trades or more), first after two weeks
of recording; promising pairs are scored forward on paper beside `twin_tight`. Nothing trades on this read. One cluster.

### Clusters 267 to 269 results (development, run 2026-11-19 11:43 UTC; holdouts stay locked)

| Rule | Trades | Sharpe | A minute / day late | Double cost | Before cost | Control mean / bar | Result |
|---|---|---|---|---|---|---|---|
| `move_fade` (267) | 1,873 | -0.93 | -1.19 | -1.26 | -0.60 | coin-flip -0.79 / 0.56 | fails |
| `move_fade_crowd` | 309 | -0.71 | -0.91 | -0.94 | -0.48 | coin-flip -0.26 / 1.29 | fails |
| `move_fade_lvn` | 763 | -0.51 | -0.72 | -0.77 | -0.24 | coin-flip -0.34 / 0.83 | fails |
| `lvn_reject` (268) | 443 | -2.41 | -3.49 | -3.89 | -0.63 | coin-flip -2.26 / -0.91 | fails |
| `inflow_majors` (269) | 43 % of days | 0.78 | 0.97 | 0.71 | | always on 1.60; random timing 0.75 / 1.50 | fails |
| `inflow_carry` | 43 % of days | 0.20 | -0.57 | 0.20 | | always on 0.00; random timing 0.12 / 1.58 | fails |

Read: fading a move to the expected-move band loses before cost as well (-0.60, -0.48, -0.24), so on these ten coins a day's move to
1.5 expected sd tends to keep going, not come back; crowding and thin-volume zones do not change that. Rejection at thin-volume zones loses
mostly to the stop shape (coin-flip sides lose almost as much). Inflows into Hyperliquid time nothing: holding the majors all the time
beat the signal (1.60 against 0.78) and random timing is as good. No opposite rule is tried: none was registered. All three clusters are
closed; nothing goes to paper. Logs: reports/research/move_fade_20261119T114347Z.log, lvn_reject_..., hl_inflow_.... Trial count 256 to 259.

## 105. Closing a leg that has run into profit: `leg_exits` (cluster 277, three rules, registered 2026-11-19 before running)

The owner, 2026-11-19: "the positions don't close properly as most ran into good profit". Measured that day on the paper books, from
the tape's hourly marks (descriptive, not a test; the tape misses the hours the PC was off, so peaks are if anything understated):

| Book | Open legs | Reached +3 % at some hour | Of those, now at or under 0 | Median given back | Closed legs | Reached +3 % | Ended at or under 0 |
|---|---|---|---|---|---|---|---|
| `stack_max` | 63 | 53 | 49 % | 10.9 points | 37 | 17 | 35 % |
| `stack_combo` | 59 | 27 | 33 % | 3.6 | 14 | 3 | 0 % |
| `stack` | 32 | 22 | 27 % | 10.3 | 53 | 34 | 35 % |

No stack has a take-profit or a trailing exit: each holds its targets until its signal changes, by design. A leg's gain is not the book's
gain, since the books are near market-neutral and a rally that lifts the longs costs the shorts, and section 90's profit lock already
reads the book-level question forward. Whether closing single legs would have paid is a question about a rule, so it is tested on the
long record. `apex/leg_exits.py`: the three daily sleeves of `apex.broad` on the Binance perp universe (xs_carry and xs_mom weekly,
ts_trend daily; broad's costs, funding and 1 % risk units), the closest long-record stand-ins for the stack's carry and trend legs. A leg's
gain is side x (close / entry - 1) in units of its 30-day daily volatility at entry; decided on a close, traded the next day; a closed leg
is flat until the sleeve's next rebalance that still holds it (Monday) or, for trend, until its sign changes; its weight is not handed to
other legs. Rules: `tp4` closes at +4 sigma; `trail2` arms at +2 sigma and closes 2 sigma under the peak; `trail3` arms at +3 and closes
1.5 under. Control: the same number of exits at random held days, 20 draws. Bar on development (2022-06-01 to 2024-12-31), in every sleeve:
the daily difference against the sleeve held as it is has a mean above zero with t of 2 or more, the rule's Sharpe beats the random-exit
mean by two of its sd, and the difference stays above zero at double cost. Holdout 2025-01-01 to 2026-09-30, once, after a pass. A pass
changes no stack: it becomes a registration for the stack's own exits and the owner's decision.

Found in the same check (operations): the testnet copy holds five legs it has been trying to close since about 06:00 UTC (CC, GRASS,
MORPHO, RUNE, WLFI, about $33,000): the testnet's own books have nothing resting within 3 % of their price, so even the owner's 3-5 %
escalation finds nothing; and three more (MON, PAXG, FARTCOIN, about $11,900) sit on the account in markets that lost their testnet book,
counted with their paper shadow as one position. Mainnet's books are deep, so this is a testnet limit, not a strategy fault, but it
distorts the testnet record and is reported on the desk.

### Cluster 266 result: `factor_zoo` (development, run 2026-11-19 12:00 to 12:54 UTC; nothing reaches a holdout)

438 formulas from Vibe-Trading's four libraries (Alpha101, GTJA 191, Qlib 158, academic), 20 skipped for want of a field, 1 error, each
through cluster 57's book at the rebalance horizon its decay sets, deflated at the firm's count plus all 438 (694). **None passed
development.** The best: `academic_bab` (betting against beta, every 20 days) Sharpe 1.36, late 1.36, double cost 1.31, DSR 0.01;
`academic_high52w` 1.26; `gtja191_096` 1.18; `alpha101_019` 1.08; fifteen above 0.75, every one with a deflated Sharpe of 0.01 or less.
The random-signal control lost at every horizon (-3.73 at one day to -0.28 at twenty), so the costs and the book are not flattering the
formulas. With 438 tries, a best of 1.36 is what chance alone gives, which is what the deflation says. Betting against beta and the 52-week
high are known published effects, but at this number of tries their figures here are not evidence of them, so nothing is admitted and
nothing goes to paper. Log: reports/research/factor_zoo_20261119T115943Z.log. One cluster as registered: trial count 259 to 260.

## Operations, 2026-11-19 afternoon (owner's go; no trial)

The owner: "try other and different ways to close the stuck positions and make sure positions don't get stuck even after the PC is
offline". Three changes, each behind a file the owner's go put in place, and two small fixes found in a review for determinism.

- **SWEEP_SPLIT** (`state/testnet/SWEEP_SPLIT`, `stack_testnet.sweep_split`). A market the paper shadow carries could still hold a real
  position on the account, left there when its close found no book (MON, PAXG, FARTCOIN, $11,900 on 2026-11-19). Every order of such a
  market went to the shadow, so nothing ever closed the account's part. Each trading pass now sends one reduce-only close of that part to
  the account, through the same checks, book band and stuck escalation as any whole close; what it closes is opened on the shadow at the
  next pass (HANDOFF "split"), so the strategy's position is unchanged and is carried by one book. Dust and the HYPE hedge are never swept.
  Tests: tests/test_testnet_handoff.py (off without the file; closes and hands over with it; never a real leg or dust).
- **EXCH_STOPS on the testnet** (`state/testnet/EXCH_STOPS`): the rehearsal of the protective stops that rest on Hyperliquid itself, 20 %
  from the mid, reduce-only, one per position (apex/live/exch_stops.py, built 2026-11-17). They work with the PC off. Mainnet's
  `exch_stops` is set true in state/mainnet/config.json, which acts only once the owner arms it. These bound a disaster on one leg;
  they are not a take-profit (section 105 tests that question).
- **The stuck whole closes** (CC, GRASS, MORPHO, RUNE, WLFI) keep the owner's 3/4/5 % escalation of 2026-11-18. Their nearest offers sat
  3.5 to 4.3 % from the testnet mid on 2026-11-19 13:00, so the 4 and 5 % steps reach most of them.
- **Determinism.** Four places built a dict or a sum by iterating a set (hl_core_exec's reductions-only targets, risk.review's turnover,
  stack_exec.sleeves_moved, dynamic's input ages), so their key order, and the order orders were built in, followed Python's hash seed.
  Each now iterates sorted keys; no value changes. tests/test_determinism.py runs two passes of the testnet copy on the stand-in exchange in
  two interpreters with different hash seeds and requires the same orders in the same sequence.
- **xyz_mm's per-market table** read the locked third with the development days; it now reads development days only (section 102).

## 106. Fixed or dynamic take-profit, everywhere, and the owner's EMA + VWAP video (clusters 278 and 279, registered 2026-11-19 before running)

The owner: "check if a smart dynamic take-profit or a fixed one would have made the system more profitable and better as a whole; test
everything to find the best; and go through the video and build and test this strategy too". Two clusters, each run only after this was
written.

**Cluster 279: `exit_suite`, five more exits on the stack's long-record stand-ins** (`apex/leg_exits.py suite`; section 105's three are
unchanged). Same books (`apex.broad`'s xs_carry, xs_mom, ts_trend on the Binance universe), same costs, same handling of a closed leg,
same random-exit control, same development dates (2022-06-01 to 2024-12-31). In units of the leg's 30-day daily volatility at entry:
`tp2` and `tp3` fixed take-profits at +2 and +3; `chand3` a trailing stop from entry, 3 below the best (it also cuts a loser at -3);
`half2` half the leg off at +2 and the rest trailing 2 under its best; `keep50` out once the gain, having reached +2, falls to half its
best ("never give back more than half"). Eight exit rules are now searched across clusters 277 and 279, so a rule passes only with the
daily difference against the held book at t of 2.7 or more (a stricter bar for the joint search), beating the random-exit mean by two of
its sd, and still positive at double cost, in every sleeve. The best by development t is reported whether or not it passes; only a pass
opens the 2025-2026 holdout, once. A pass changes no stack: it is a registration for the stack's own exits and the owner's decision.

**Cluster 278: `vwap_ema`, the video** (Roboquant's "Daily Anchored VWAP Signal Strategy", shown at +381.9 %, 396 trades, 56.6 % won,
Sharpe 1.66, 24.2 % drawdown, profit factor 1.92 from September 2023 to September 2026; instrument and EMA length not shown). What it
teaches: an EMA and the day's anchored VWAP on a 3-minute chart; trade the side the EMA sits from the VWAP; enter when a candle wicks
through the VWAP; exit when a candle breaks the EMA. Read here (`apex/vwap_ema.py`): the ten coins of data/m1 (Binance perps, as
`move_fade`), 3-minute bars by the UTC clock, VWAP anchored at 00:00 UTC, EMA of 9 bars. Long when EMA is above VWAP and a bar's low is at
or under VWAP with its close above; short the mirror; never the day's first bar; in at the next bar's open as a taker; one position per
coin; out by the day's last bar. Three readings, the take-profit question asked of this rule too: `vwap_ema` as taught (out at the next
open after a close through the EMA); `vwap_ema_fixed` (stop at the signal bar's wick, take-profit at 2R, stop first inside a bar);
`vwap_ema_trail` (same stop, trailing 1R under the best close once 1R up). Costs 6.5 bp a side as taker (4.5 fee and 2 slippage), 1.5 bp
for a take-profit resting order; a tenth of capital a trade. Gates per reading (as `move_fade`): Sharpe above 0.75, positive with entry a
minute late and at double cost, 100 trades at least, above the mean plus 2 sd of 20 coin-flip controls on the same entries and exits.
Development 2024-01-02 to 2025-12-31; a pass opens 2026-01-01 to 2026-09-30 once, and is a paper book at most. Known before running:
every minute-level rule tried here so far lost to costs at 6.5 bp a side (sections 99, 101), and this one trades often.

## 107. Exits chosen per market, and exits learned by models: `exit_learn` (cluster 280, four readings, registered 2026-11-19 before running)

The owner: "check the smart and dynamic take-profit across all our strategies; each market will have different triggers, which could be
machine learned to optimise". Clusters 277 and 279 ask whether one exit rule helps a whole sleeve. This asks whether choosing per market,
or letting a model choose, does better, with nothing chosen on data it is then scored on. Same books (`apex.broad`'s xs_carry, xs_mom,
ts_trend on the Binance universe, broad's costs and funding), the same eight rules plus holding as the sleeve does, the same handling of a
closed leg (flat until the sleeve's next rebalance), development 2022-06-01 to 2024-12-31. `apex/exit_learn.py`:

- `pick_coin`: every 1 January and 1 July, for each coin, the rule (or holding) whose daily P&L on that coin was best over the two years
  before, used for the next six months. Each market gets its own trigger.
- `pick_pooled`: the same choice made once per sleeve for all coins: the control for "per market".
- `exit_meta`: on each day a held leg is 1 sigma or more in profit, logistic regression (scikit-learn, L2, C 1.0, standardised) on what is
  known that day (gain, peak and give-back in sigma, days held and since the peak, volatility against entry, 20-day trend, 7-day funding
  and its change, 14-day RSI, distance from the 20-day high or low, volume against its 30-day median, Bitcoin's trend, the coin's
  cross-sectional rank; each signed by the leg's side) predicts "the leg loses over the next 5 days"; refitted each half-year on every
  labelled day before the refit less a 5-day embargo; the leg is closed the first day the probability is 0.55 or more.
- `exit_peak`: the owner's "learn the perfect exit point". Same days and features; the label is "at most 0.5 sigma more gain is reached in
  this episode's next 30 days" (the top is about here). Gradient-boosted trees (scikit-learn HistGradientBoosting: 200 rounds, rate 0.05,
  15 leaves, 100 rows a leaf at least, L2 1.0, random_state 0), the same refits with a 30-day embargo; closed at a probability of 0.6.

Twelve ways out have now been searched (clusters 277, 279, 280), so a reading passes only with the daily difference against the held
sleeve at t of 3.0 or more, beating the same number of random exits by two of their sd, and positive at double cost, in every sleeve;
`pick_coin` must also beat `pick_pooled` with t of 2 or more, or per-market choice is not shown. Reported, never gates: each coin's
choices, how often they changed, each model's out-of-sample AUC and share of days closed, the logistic coefficients. A pass opens 2025-2026 once and changes no stack. Known before running:
choosing among nine options per coin from two years of one coin's history has little data per choice, which is why the pooled control
and the stricter bar are there.

### Results recorded 2026-11-20 00:40 UTC (queue of 2026-11-19 13:03; development only, no holdout opened)

- **Cluster 265 `flow_mm` (section 97), the re-run after the fill fix: fails.** 12 days, 8 of development, 79 coin-days. The gated quotes
  made -3.14 bp per dollar quoted (105,157 fills, t -14.8), plain quoting -3.19, the random gate -3.19, skew -3.19; the gate beat random
  with t 7.0 and moved the 30-second markout by 0.05 bp (bar 0.5); the model's mean IC 0.015. Resting orders on the crypto majors at the
  base 1.5 bp maker fee lose to adverse selection, as every earlier maker reading here: no paper book.
- **Cluster 277 `leg_exits` (section 105): all three fail, every sleeve.** Closing a leg on profit made each sleeve worse, and worse than
  closing the same number at random: xs_carry (held, Sharpe 1.05) tp4 0.38, trail2 0.60, trail3 0.42, against random exits 0.92 to 1.02;
  xs_mom (0.47) 0.08, -0.03, -0.05; ts_trend (0.13) -0.14, -0.13, -0.25. Daily differences -0.37 to -0.79 bp, t -0.45 to -2.34, worse at
  double cost. Read: the legs that run into profit are the ones these sleeves earn on, so a take-profit cuts the winners; holding to the
  signal, as the stacks do, is better on this record. The give-back the owner saw is real but taking it costs more than it saves.
  Clusters 279 and 280 (sections 106 and 107) were written and committed (cloud 14:20 to 14:45 UTC) before this ran at 16:27 UTC and
  before anyone saw it; they were appended here only now because the PC was out of reach. Their rules are as written then.
- **Cluster 271 `per_market` (section 100): fails.** Trend lookbacks chosen per market each year from the two before: mean Sharpe 0.27
  over 120 market-years, against 0.31 for one pooled choice and 0.39 for the fixed lookbacks (t -0.60 and -1.93). Choosing per market
  fitted noise; the fixed lookbacks stand.
- **Correlation map (measurement, no trial).** 14 streams; the running sleeves' diversification ratio at equal risk is 2.02. Groups that
  move together: band, chassis_two and ts_trend (0.63 to 0.91); carry and xs_carry (0.51); crypto_book and fund (0.70). The weekend fade
  and the HYPE hedge correlate with nothing above 0.1. reports/corr_map.md.
- **Not run:** venues_bybit and venues_okx (the PC's DNS failed at 16:29 UTC, getaddrinfo), venues_mt5 (MetaTrader 5 not open), so
  cluster 270 `cross_venue` had no venue data and stopped; `xyz_mm` (cluster 274) timed out at 3 hours after 9 of 15 days (it now has
  12 hours). None of these counts as run.

Trial count 260 to 265 (flow_mm 1, leg_exits 3, per_market 1).

### Clusters 278 to 280 results (development, run 2026-11-20 00:34 to 00:41 UTC; no holdout opened)

- **Cluster 279 `exit_suite`: all five fail.** Development Sharpe against the sleeve held as it is (xs_carry 1.05, xs_mom 0.47,
  ts_trend 0.13): tp2 -0.13 / -0.43 / 0.08, tp3 -0.11 / -0.16 / -0.36, chand3 0.95 / 0.15 / -0.09, half2 0.09 / -0.10 / -0.06, keep50
  0.79 / 0.21 / -0.05. Every daily difference is negative (t -0.21 to -2.21) and none beats closing at random.
- **Cluster 280 `exit_learn`: all four fail.** `pick_coin` (each coin's best exit from its last two years) 0.27 / -0.08 / -0.41, worse than
  `pick_pooled` (t -1.0 against it), which chose "hold" at every refit. `exit_meta` 0.99 / 0.46 / 0.19 (out-of-sample AUC 0.503: no skill
  at "the leg loses next"). `exit_peak` 0.62 / 0.33 / 0.17: its gradient-boosted model does see tops (out-of-sample AUC 0.61 to 0.62), but
  closing there and coming back at the next rebalance costs more than the give-back it avoids. Read: on these books the leg that runs is
  the leg that earns; no fixed, trailing, per-market or learned exit of the twelve tried improves holding to the signal.
- **Cluster 278 `vwap_ema`: all three fail, far.** 94,889 to 105,345 trades in two years (130 to 144 a day across ten coins), Sharpe -34
  (as taught), -32 (fixed 2R), -32 (trailing), mean -11 to -13 bp a trade, win rate 15 to 31 %. Before cost -0.03, 1.05 and 2.66: the
  exits with a stop have a sliver before cost that 13 bp of round trip removes many times over. The video's +382 % is not reproduced on
  crypto perps at taker costs.

Trial count 265 to 277 (exit_suite 5, exit_learn 4, vwap_ema 3).

### Operations, 2026-11-20 00:30 to 01:00 UTC (owner's go)

- Why the testnet account fell $5,300 and stopped closing: from 2026-11-19 12:20 to 2026-11-20 00:52 UTC every hourly pass refused to
  start ("could not read the account's margin mode (ConnectionError)") and the copy ran paper only, so nothing on the account was traded.
  Since 2026-11-17, 48 of about 80 passes ended the same way. The PC's DNS failed for hours (getaddrinfo on api.hyperliquid.xyz in the
  ledger's child errors, 14:31 to 19:33 UTC), and the loop process stayed broken after the network came back while the app's own reads
  worked: a restart at 00:52 traded at once. Fixed: a pass that cannot reach the venue is tried again every 5 minutes (8 times), its HTTP
  session is reset, and after an hour of failures the loop exits so the keepalive starts a fresh process.
- RESTING_CLOSES (state/testnet/RESTING_CLOSES): a whole close that finds nothing inside its band rests as a reduce-only post-only limit
  one tick inside the far touch, within the close band of the mark, and stays on the exchange between passes and while the PC is away;
  each trading pass cancels the runner's resting closes before it reads the account. First pass, 00:52: SWEEP_SPLIT closed FARTCOIN
  ($3,060) and PAXG ($4,053); MON's close rested at 54 bp from the mark and was 89 % filled within minutes; GRASS and RUNE are closed;
  CC, MORPHO and WLFI are partly closed. 43 protective stops rest on the testnet exchange (EXCH_STOPS). Mainnet's config now has
  exch_stops true (it acts only when armed).

## 108. The testnet copy and the mainnet pilot follow `stack`, the core without the added signal sleeves (owner's go 2026-11-20; operations, no new trial)

The owner, 2026-11-20, after the testnet drawdown: "make sure we're not stacking extra irrelevant signals in bad positions"; "yes, do everything that's best".

**The forward record that prompted it** (paper runners at mainnet prices, fees and funding charged, read 2026-11-20 04:30 UTC from each runner's start):

| runner | from | return | worst drawdown | gross / equity |
|---|---|---|---|---|
| `paper` (hl_core: carry and the hedge, cluster 20) | 11-05 | +2.41 % | 0.25 % | 1.06 |
| `stack` (hl_core targets, the HYPE hedge, the weekend fade) | 11-06 | +3.01 % | 1.03 % | 2.76 |
| `stack_lab` | 11-08 | +2.50 % | 1.57 % | 3.00 |
| `stack_c` | | +1.63 % | 1.02 % | |
| `stack_max` (adds trend, ML, macro, bayes_band, the carry lever) | 11-08 | +1.51 % | 1.31 % | 3.97 |
| `stack_n` | | +0.14 % | 1.82 % | |
| `stack_combo` / `stack_all` / `stack_best` / `stack_dyn` | | -0.19 / -0.33 / -0.32 / -0.53 % | 1.34 to 1.51 % | |

Shadow books, same days: `trend` +2.34 % (DD 1.14 %), `xs_ml_net` -0.19 %, `unlock_hl` -0.51 %; standalone books in no stack runner: `premium_fade` -9.27 %, `xyz_carry` -2.93 %.

**What this is not.** Twelve to fifteen days, ten runners: picking the best of ten on two weeks is selection, not evidence, and the added sleeves were admitted on longer histories (clusters 138, 234). Nothing here changes a signal, a weight or a rule. It changes which already-registered runner the testnet copy (state/testnet/runner.txt) and the unarmed mainnet pilot (state/mainnet/config.json "runner") follow: from `stack_max` and `stack_combo` to `stack`, the runner with the fewest parts, every one of which has its own registered record. Every paper runner keeps running unchanged, so the comparison continues on the same footing.

**Review, fixed now.** At 4 weeks from 2026-11-20 and again at 12 weeks, each paper runner's net return, worst drawdown and Sharpe over the same days. The copy goes back to `stack_max` (or to another runner) only if that runner beats `stack` on Sharpe over the same window and its drawdown is no deeper; the owner decides. Leverage on the core is already registered and scored forward: `pm_core_15` and `pm_core_20` (cluster 61, L 1.5 and 2) and `core_turbo_20` / `core_turbo_30` (cluster 54); none of them is traded until its own verdict.

**Mechanics.** The switch uses the existing handover (stack_testnet.handover: stack_max's snapshot, shadow book, stops and funding state move to stack/testnet, the old folder keeps owned.handed_over.json). The first `stack` pass closes the legs only the added sleeves held. The desk's count from the reset (2026-11-18 02:11:30) is not reset; the runner line shows the switch.

## 109. `stack_core`: the carry at 3x, the hedge, the weekend fade and one trend sleeve (owner's pick 2026-11-20; operations, no new trial)

The owner, 2026-11-20, shown the forward scoreboard of every book at mainnet prices (66 daily records, 5-19 Nov) and four mixes, chose "Carry 3x + bayes_band" for the mainnet $5k book and the testnet copy.

**What the scoreboard showed (paper, mainnet prices, fees and funding):** `core_turbo_30` +9.32 % (DD 1.81 %), `core_turbo_20` +6.18 % (1.21 %), `hl_core` +3.11 % (0.61 %); `bayes_band` +8.46 % (2.84 %), `chassis_refined_gold` +7.73 %, `chassis_robot_breakout` +7.63 %, `trend` +2.34 %, whose daily returns correlated 0.98-1.00 with one another over 9-19 Nov: one bet, not four. `macro_shadow` -1.37 %, `xs_ml_net` -0.19 %, `unlock_hl` -0.51 %. Over 9-19 Nov, summed as fractions of capital: `full_stack_max` +2.21 % (DD 3.31 %); `core_turbo_30` + `weekend_fade` + 0.25 x `bayes_band` +7.59 % (DD 2.31 %).

**The book.** hl_core's targets (hl_core_exec.TARGETS), the carry leg at `CORE_CARRY_MULT` 3.0 throttled by cluster 54's rule (x max(0, 1 - drawdown / 25 %), dynamic.throttle on the book's own risk.json), the HYPE hedge (paper; none on mainnet, where the pilot has no hedge), the weekend fade, and `bayes_band` at `CORE_BAND_WEIGHT` 0.25. stack_max's limits, margin target, net caps and cut order; the margin fit gives up the lever above 1x first. On mainnet the pilot's own limits stay: 2x gross, 25 % a coin, 4x turnover, flat at a 10 % drawdown or a 3 % day, exchange stops 20 % from the mid. The 2x gross cap scales the whole mainnet book down when the 3x carry would pass it.

**What this is not.** Eleven to fifteen forward days, and the mix was picked after seeing them: the record flatters it. It is an operations choice among books that each have a registered record, scored forward as `stack_core` from 2026-11-20. Every other runner keeps running. Review at 4 and 12 weeks against `stack`, `stack_max` and `core_turbo_30` on the same days, as section 108; a drawdown past 10 % flattens the mainnet book by its own stop whatever the review says.

**Amendment, 2026-11-20 06:00 UTC (owner: "yes 5x on test net max it out").** `stack_core` on paper and on the testnet runs the carry at 5x (`CORE_CARRY_MULT`), throttled by the same drawdown rule, and without the HYPE hedge (+0.18 % over 5-19 Nov as `hype_carry`). With the hedge in, the margin fit sizes the book against the HYPE it holds and had already cut the 3x lever to 2.5x; without it the book rests on the account's cash, as the mainnet pilot's does, and stack_max's limits (6x gross, 125 % a coin, flat at 25 % drawdown or an 8 % day) and the exchange stops bound it. No forward record exists at 5x: the registered levels are 2x and 3x (cluster 54). The mainnet pilot is unchanged: carry 3x (`mainnet.MAINNET_CORE_CARRY_MULT`), 2x gross cap, 10 % / 3 % stops.

## 110. `whale_exit`: when the best wallets leave a coin, cut what moves with it (cluster 281, registered 2026-11-20 before any of it was computed)

The owner, 2026-11-20: "a whale account closes, maybe we should close other trades that correlate with it". wallet_book (section 43) records the ranked cohort's positions hourly from 2026-11-11, and its 24-hour change (`ranked_chg`) is already scored per coin by fwd_desk. This asks a different question: does a sudden exit by the cohort warn about the coins that move with that coin, and does acting on it pay inside a stack?

**Event.** At the close of hour h, for a crypto perp c with at least 5 ranked wallets holding it at h-1: `ranked_pos(h-1) > 0` and `ranked_pos(h) <= 0.5 x ranked_pos(h-1)` (the cohort cut half or more of its long in one hour); the mirror for shorts covering half or more. One event per coin per 24 hours.

**Cluster.** The coins whose hourly returns over the 30 days before h correlate with c's at 0.8 or more, c included, computed on bars closed by h.

**Measures (forward only; no backtest exists for these snapshots).** (a) The sign-adjusted return of c and of each cluster coin from h+1 to h+24 against the same coin's return over 24 hours starting at hours drawn at random from the same weeks (the control). (b) An overlay on `stack_core`'s paper book: its legs in the cluster on the cohort's side are halved at h+1 for 24 hours, paying 4.5 bp a side on the notional cut and restored; scored as the change in the book's net return.

**Verdict at 12 weeks from 2026-11-20.** CANDIDATE if (b) adds to stack_core's net return with t of 2 or more over the events and (a) beats its control; otherwise FAILED. CANDIDATE changes nothing by itself: an overlay in any traded book is the owner's decision. Trial count goes to 278.

## 111. `cap_switch`: Binance shortening a perp's funding interval as a crowding alarm (cluster 282, registered 2026-11-20 before any of its data was downloaded)

From the owner's request to combine systems: since 2025-05-02 Binance moves a USD-M perp to hourly settlement when a settlement hits the funding cap or floor (apex/venue_profiles.py links the notice). The switch is in the public funding record, so it is known when it happens. The rule, fixed in apex/cap_switch.py before any file was downloaded:

- **Event:** a settlement whose gap from the previous one is shorter than the gap before it, in whole hours (8 to 4, 8 to 1, 4 to 1); one per symbol per 7 days. The crowded side is the sign of the last funding rate at or before it.
- **Trade:** short the crowded side from the first daily close after the event (data/universe), held 3 days (judged); 1 and 7 days reported only. Net = price move against the crowd + funding collected over the hold - 13 bp.
- **Control:** the same symbol on days with the same funding sign and no event within 7 days, same hold and cost.
- **Periods:** development, events before 2025-07-01; holdout from then, opened once.
- **Bar:** mean 3-day net above zero with t of 2 or more, and above the control's mean, in each period. A pass changes nothing traded by itself: a sleeve, or a signal for the propagation engine (Hyperliquid's same coin), is a further registration and the owner's decision.

Data: monthly fundingRate files from data.binance.vision for every symbol in data/universe, 2023-01 on (public, no key). Trial count goes to 279.

## 112. `alloc_shadow`: the allocator in shadow, clone guard and account net cap against fixed shares (cluster 283, registered 2026-11-20 before any score was read)

For the main agent to merge into docs/HL_EDGE.md and raise the trial count. Code: `apex/fund/alloc_shadow.py`, tests `tests/test_alloc_shadow.py`.

**What it tests.** Whether two account-level limits, applied across the live added sleeves (trend, ml, macro, bayes_band), lower drawdown without costing return, against the fixed shares stack_max uses now (1.0 each, bayes_band at STACK_BAND_WEIGHT 0.12).

**The rule.** Each tick, from the books' approved shares:
1. `clone_guard.guard`: books whose daily returns correlate 0.90 or more over 60 days (complete link, 10 shared days at least) count once: the group's gross share is cut to its largest member's.
2. Account net cap: sum each coin's signed weight across all books. If net crypto passes NET_CRYPTO_CAP or net xyz passes NET_XYZ_CAP (stack_exec, 0.10 each), the books pushing the net that way are scaled by one common factor until it sits at the cap. Books pulling the other way are left alone. It only ever lowers a share.

It writes `state/fund/alloc_shadow.json` and keeps each day's first tick in `state/fund/alloc_shadow_log.json`. Nothing trades differently: no live path reads either file.

**The control.** The fixed shares, scored on the same days from the same daily files: `python -m apex.fund.alloc_shadow score` (return, max drawdown, Sharpe on 365 days, worst day, for both series). A day's weights are the first tick logged that day, applied to that day's return.

**The bar.** After 8 weeks of logged days: PASS if the shadow's max drawdown is lower than fixed's, and its total return is no more than 10 % below fixed's (shadow >= fixed - 0.10 x |fixed|, a relative tolerance). Otherwise FAIL. Before 8 weeks the score reports NOT YET.

**The holdout.** The forward days only. No backtest of this allocator was read before registering; `replay()` exists for tests and holds today's legs fixed, so it is not evidence.

**One cluster.** One trial: shadow against fixed, 8 weeks. The guard and the cap are not scored apart; if the bar is missed no part is kept on a post-hoc look at which half helped.

Not decided here: promoting it. A pass would be a proposal for the owner to confirm, as with any other book. Trial count goes to 280.

## 113. `copy_book`: vetted wallets and vaults mirrored an hour late, against random wallets (cluster 284, registered 2026-11-20 before any vet or return was computed)

The owner asked for a copy layer for APEX 2.0. What was already tested here and is not rebuilt: wallets ranked by past PnL skill (cluster 39, missed t; its beat over random wallets was noise), the top vaults by past return over volatility (cluster 40, dropped), mirroring one wallet's fills (section 43: a sample of one), and the ranked cohort's mean tilt as a daily rank book (`whale_follow`, `whale_edge`, section 46, running). Nothing here ranks accounts by return.

**What it tests.** Whether following every account that passes risk rules which do not look at return, as a position mirror at each account's own leverage, an hour late, with a stop on each account, beats following the same number of accounts picked at random from the same universe, after costs.

**The rule** (`apex/copy_book.py`, every number a named constant there):
- Universe at a vet: every account read in the wallet book's newest snapshot (ranked and big) and the vault book's (user vaults; HLP left out) with account value of $10,000 or more.
- Vet every 7 days, on what is known then: PnL history (portfolio, allTime) at least 60 days old with 10 points; worst drawdown of PnL over account value in the last 365 days at most 30 %; turnover seen between consecutive recorded hours at most 1.0 times account value a day over the last 168 hours, with 72 pairs; the median hour's largest coin at most 50 % of gross notional, and not flat in every hour; `apex/provider_audit.py` on its fills since 60 days before the vet not DANGEROUS, and fills that reach back. Every account that passes is followed at equal weight.
- Each hour t, each followed account's sub-book trades to that account's position value over account value per coin from the snapshot of hour t-1 (each coin clipped at 3, gross scaled to 3), at the snapshot marks of hour t. 6.5 bp on every dollar traded (taker 4.5 plus 2 of slippage); changes under 0.1 % of the sub-book not traded. Funding not charged (both books alike).
- Auto-stop: an account is dropped for good when its sub-book's return since it was followed trails its record's pace (geometric daily PnL return over the 60 days before the vet, compounded over the days followed) by more than 10 points; its equity is shared among the rest.
- At each vet the equity is shared equally across the new set; leaving, joining and resizing pay the cost.

**The control.** `copy_random`: 20 books of the same number of accounts drawn at random (seeded) from the same universe at each vet, run the same way without the stop; its daily record is their mean.

**The bar.** After 8 weeks forward, the daily difference `copy_book` less `copy_random`, both after costs, has a mean above zero with t of 2 or more: CANDIDATE. Otherwise FAILED. CANDIDATE changes nothing by itself: any traded copy is a new registration and the owner's decision.

**The holdout.** None: forward only. Scored from the first whole UTC day after the first vet and never before 2026-11-21. No backtest exists or is possible (positions are recorded from 2026-11-11 only).

**Record.** `state/fund/hl_shadow/copy_book_daily.parquet` and `copy_random_daily.parquet` (one `net` per finished UTC day, never rewritten), verdict in `copy_book_summary.json` there, vets in `state/copy_book/vets/`. Paper only: no order path.

One cluster. Trial count goes to 281.

### Amendment to section 110 (2026-11-20, before any event was found; no rule change, no new trial)

Cluster 281 was already registered in docs/HL_EDGE.md section 110, so `apex/whale_exit.py` follows it as written: 5 ranked holders at h-1, a cut of half or more in one hour (shorts mirrored), one event per coin per 24 hours, the cluster at correlation 0.8 over 30 days of hourly returns closed by h, measure (a) against random start hours in the same week, measure (b) halving stack_core's cluster legs on the cohort's side for 24 hours at 4.5 bp a side, verdict at 12 weeks from 2026-11-20. The request that produced this module also named 60 days, 0.7, "a skilled wallet by the copy book's vetting" and horizons of 1 and 4 hours; none of those is used, as the registration differs and was to be followed exactly.

Readings the section left open, fixed now, to be appended to section 110:
- Hours are 1-hour bars by opening time. The snapshot of hour h is known at the close of bar h; the cut is made then and held over bars h+1 to h+24; returns are close of bar h+24 over close of bar h.
- ranked_pos at h-1 and h is taken over the ranked wallets read in both hours (account value $1,000 or more, clipped at 3, as wallet_book), so a wallet unread in one hour, or the weekly change of cohort, is not read as a cut. The 5 holders are counted at h-1 on the same wallets. A missing hour on either side is no pair.
- Cluster candidates: coins with 5 ranked holders at h-1, plus stack_core's legs at the event. A pair needs 600 shared hourly returns of the 720.
- Sign: the adjusted return is what cutting the cohort's side earned (minus the return after a long was cut, the return after a short was covered). (a) beats its control when the mean over events of (event less control) is above zero, each event the mean over its cluster's coins. The control is 20 start hours drawn (seeded) from the UTC Monday-to-Monday week of h; an event is scored once that week's last window has closed.
- (b): stack_core's legs (perp notional over its paper equity, as profit_lock reads its book) are recorded by this module once per stack_core pass from 2026-11-20 (they cannot be recovered for earlier hours). The legs cut are those held at h+1 on the cohort's side; each hour they are halved at the size stack_core then holds; cut and restore pay 4.5 bp. The leg over bar b is the last record at or before b's opening, at most 3 hours old; an event without such records through the window is not in (b). t is over the events where the overlay cut something; events with nothing to cut are kept with (b) 0.
- 1 and 4 hour horizons are not recorded.

Shadow only: it writes `state/whale_exit/` (events, legs, scores, summary) and nothing any book reads. No trial count change: cluster 281 is already counted.

## 114. `outcome_basis`: an outcome market against its own perp, the gap hedged with that perp (cluster 285, registered 2026-11-20 before any of it was run)

Code: `apex/outcome_basis.py`, tests `tests/test_outcome_basis.py`. Written in the cloud, which has no data, so nothing has been run and no value of it has been seen. The cluster number is the next free one after 284 if no other registration takes it first.

**What was done before.** Cluster 127 (`outcome_fair`, section 17) uses the same signal, a lognormal chance of finishing above the strike against the outcome's price, and holds the cheap side to expiry **unhedged**. It is scored forward by `hl_outcomes` and has no result recorded in this file. Cluster 128 (question sums), 139 (who earns as maker) and section 70 (`outcome_taker`, net taker flow) ask other questions. No study hedged an outcome with its perp, so this is not a repeat. It is also not a second chance at 127: the signal and its 5-cent bar are 127's and are not changed, 127 keeps its own verdict, and this module never reads 127's scored file.

**What it tests.** Whether the price an outcome market quotes differs enough from what its own perp's price and volatility imply to pay after a delta hedge in that perp. 127's result is mostly the perp's direction over the hold. Hedging leaves the gap, less what the hedge costs.

**The rule** (`apex/outcome_basis.py`, every number a named constant there):
- **Data.** Only what `hl_outcomes` has recorded since 2026-11-07: snapshots under `data/hl/outcomes/<date>.parquet` (books, perp price, strike, expiry). There are no venue reads and no candles.
- **Signal.** `hl_outcomes.candidates` at each recorded snapshot (binary price contracts, 2 to 168 hours to expiry, spread 8 cents or under, $100 or more at the touch, the model 5 cents or more beyond the price), first qualification per outcome only. Volatility comes from the recorded perp price's hourly returns over the 45 days before, at least 72 of them, with shut and open sessions apart as `hl_outcomes.bucket_variance` does. Only hours closed by the snapshot are used.
- **Outcome leg.** $100 of the cheap side: Yes at the ask, or No at one less the bid. The fee per share is `outcome_taker.FEE`, zero while the venue charges none. The payoff is 1 a share if the books read it settled for that side: the last mid was 0.9 or above, or 0.1 or below, and the outcome had been gone for an hour, as `outcome_taker` reads it. An unread result is not scored.
- **Hedge.** The binary's delta under the same model, in perp dollars: minus shares x delta x price for Yes, plus for No, capped at 50 times the stake.
  - Set at entry, then re-set at the first snapshot at or after each whole UTC hour (within 15 minutes), until an hour before expiry. A change under 10 % of the stake is not traded.
  - Closed at the last recorded perp price at or before expiry within 20 minutes, else the first after it within 20 minutes. With neither, the position is not scored.
  - Why 50: a 24-hour binary near its strike needs about 30 to 40 times its stake in perp at 2.5 % daily volatility. At 20x leverage that is about $250 of margin for each $100 stake.
- **Costs.** Perp per side: Hyperliquid taker from `apex/venue_profiles.py` (4.5 bp) for crypto perps. Builder markets pay `hl_xyz`'s standard 9 bp, as growth mode's history is not recorded and its tenth is not assumed. Both add 2 bp of slippage. The hedge's funding is not in the snapshots, so |hedge| pays the floor, 0.00125 % an hour, as a cost on either side.
- **Net** per position: (payoff x shares - stake + hedge P&L - perp costs - funding) / stake.

**The control.** Random entry times. For each scored position there are 20 draws, seeded by SHA-256 of the outcome and the draw, of a snapshot of the same outcome that passes every filter but the 5-cent gap. Each draw takes the same side at that snapshot's price and is hedged and closed the same way. Draws never fall past the window being judged.

**The bar, on the development two thirds.**
- At least 60 settled positions over 15 (perp, expiry) groups.
- The mean net is above 0 with t of 2 or more. t is over group means, since strikes on one perp and one expiry are one bet.
- The mean of (net less its control) is above 0 with t of 2 or more, computed the same way.
- The mean net stays above 0 at double cost: perp costs twice, and the outcome bought half a spread worse.

Reported and never gated: the unhedged return of the same positions (127 is the judge of that form), the hedge's cost, and the result by perp and by hours to expiry.

**The holdout.**
- The split is the span recorded on the first run whose development has the 60 positions and 15 groups: two thirds development, the last third locked.
- It is frozen in `reports/outcome_basis_split.json` and never moved. Snapshots after its end are not part of this study.
- Runs before then print counts only and freeze nothing.
- The locked third opens once, only after development passed and the record has gone 169 hours past its end, so every locked position has settled.
- It is judged the same way except that it has no minimum count.

**Known weaknesses.** Settlement is read from the books, a stand-in for the venue's record, as in 127, 139 and section 70. The hedge closes at a recorded mid, not the contract's settlement source, so a result near the strike can be scored wrongly either way. Hourly re-hedging of a high-gamma claim at taker cost may cost more than the gap, and that is part of what is tested. Recorded volatility starts 2026-11-07, so the first three days give no entries.

**Passing changes nothing traded.** It earns a paper registration, and any order path is the owner's decision.

**One cluster.** Trial count goes to 282.

## 115. `delist_peers`: what a delisting notice does to the delisted coin's sector peers (cluster 286, registered 2026-11-20 before any of it was run)

Code: `apex/rule_events.py`, tests `tests/test_rule_events.py`. Written in the cloud, which has no data, so nothing has been run, and no event count or return has been seen. The cluster number is the next free one after 285 if no other registration takes it first.

**What was asked and what was already done (not built again).** The request had two parts: (a) Binance rule-change notices, covering margin tiers, funding interval, leverage and monitoring tags, and (b) delisting peer rotation. Part (a) is already tested:
- Monitoring tags and spot delistings on the coin itself: cluster 204, `warned_short`, section 30. It failed on its control, and no other floor, hold or split is to be tried.
- Cuts in maximum leverage and margin tiers: cluster 207, `leverage_cut`, section 32. It failed on its control, and raises are not to be tried as a long.
- A shortened funding interval: cluster 282, `cap_switch`, section 111. It is registered and queued, read from the funding record, which carries each switch at its settlement.

So (a) adds nothing new and is skipped. Part (b) is new. `apex/shocks.py` writes delisting notices forward with their sector links but tests nothing.

**What it tests.** Whether the coins that share a sector with a coin Binance announces it will delist move, against the BTC hedge, more than the same coins do on ordinary days. The sign is an open question. Contagion says the peers fall, because the notice marks the sector as weak. Rotation says they rise, because holders move to the nearest survivor.

**The rule** (`apex/rule_events.py`, every number a named constant there):
- **Event.** A UTC day D on which a spot delisting notice was released (`data/notices/notices.parquet`, kind `delist`, "Binance Will Delist X on date") for a coin with a perp in `data/universe`.
- **Peers.** For each coin delisted on D, up to 10 coins sharing a CoinGecko sector with it (`data/events/sectors.json`, today's lists). They are ordered by most shared sectors, then the larger 30-day median volume to the day before, then name, as `apex/shocks.py` orders its sector links. A peer must:
  - be over cluster 204's floor on D ($2M a day 30-day median to the day before, 60 days of prices);
  - not be BTC, which is the hedge;
  - have had no notice of either kind within 14 days either side of D.

  The day's basket is the union over its delisted coins. A day needs 2 peers or more.
- **Entry** is at the close of bar D. `data/universe`'s daily bars close at 24:00 UTC, which is after any release that day, and the code asserts it. Entry one day late is the stress.
- **Measure.** The basket's equal-weight return less BTC's, from the close of D to the close of D + h, for h of 1, 3, 7 and 14 days. 7 is judged. A peer whose prices stop keeps its last price.
- **Trade.** side x (basket less BTC return) - side x (the basket's funding less BTC's over the hold) - 36 bp. The 36 bp covers both legs in and out: 5 bp taker plus 6 bp slippage a side on the peers, 5 plus 2 on BTC. Double cost is 72 bp.

**The control.** The same basket's coins on random days. 20 days are drawn, seeded by the event day, from the same period. Each drawn day must be 14 days or more from any event day, have 2 or more of the coins over the floor, and have none of them with a notice within 14 days. The measure is the same.

**The bar, on the development two thirds.**
- 20 event days or more.
- (event less control) at 7 days with |t| of 2 or more over event days. Its sign fixes the side, so this counts as two trials.
- The trade's mean above 0 with t of 2 or more.
- The trade's mean above 0 one day late and at double cost.

**The holdout.**
- Event days are taken in order: the first two thirds are development and the last third is locked.
- The split, which is the first locked day, and the last day are frozen in `reports/rule_events_split.json` the first time the events are counted or run. That freeze uses counts only and is never moved. Notices added later are not part of this study.
- The holdout is opened once and only after development passed.
- It is judged on development's side: (event less control) x side above 0 with t of 2 or more, the trade above 0 with t of 2 or more, and late and double cost above 0.
- `python -m apex.rule_events count` prints event days by period and reads no return.

**Known weaknesses.**
- The sector lists are today's and hold up to 100 coins each by today's value. A coin later delisted may have dropped out of them, so its event is lost, a look-back flaw as in cluster 165.
- Notices batch coins, and 7-day windows of nearby event days overlap, so t is optimistic.
- Release times are the catalog's and could have been edited later.
- Days with few peers are noisy, and the median basket size is reported.

**If it fails.** No other horizon, sector source, peer count or quiet window is tried.

**Passing changes nothing traded.** A sleeve, or a signal for the shock propagation work, is a further registration and the owner's decision.

**One cluster, two trials** (the sign is chosen on development). Trial count goes to 284.

## 116. `funding_exits`: three exit rules for the hedged cross-venue funding gap (cluster 287, registered 2026-11-20 before any of it was run, and before cluster 270 itself has run)

Code: the "exits for the funding gap" section of `apex/cross_venue.py` (`python -m apex.cross_venue exits`), tests `tests/test_funding_exits.py`. Written in the cloud, which has no data, so nothing has been run. Cluster 270 stopped on 2026-11-19 for want of Bybit data, so neither its result nor any of this has been seen. The cluster number is the next free one after 286 if no other registration takes it first.

**Why a new cluster, not a variant of 270.** HL_EDGE registers exit rules on a running trade as clusters of their own: 277 `leg_exits`, 279 `exit_suite` and 280 `exit_learn` each tested exits on cluster 57's sleeves as a new cluster with one trial per rule. The one variant read under an earlier cluster's registration (274 with 275's gate) was written into that registration before it ran. Section 100 says nothing of the kind for 270, so this follows 277.

**What was done before.** Twelve fixed, trailing, per-market and learned exits on the unhedged carry, momentum and trend sleeves all failed (clusters 277, 279, 280): the leg that runs is the leg that earns. Those were one-legged directional books. This trade is market-neutral by construction: it earns a funding gap and pays the basis. Its P&L is mostly carry, and a gap that closes or reverses stops paying, so whether to hold to the next Monday is a different question.

**What it tests.** Whether any of three exits, added to cluster 270's `funding_gap` entries as registered, beats holding to 270's own Monday re-test.

**The trade, unchanged from 270.** Per coin on two venues (Binance-Bybit, Binance-Hyperliquid, Bybit-Hyperliquid): on Mondays, short the venue whose last-7-day funding is higher and long the other, with equal dollars. The trade is taken only when the last week's gap is at least twice the four legs' round trip, and is re-tested each Monday. Weights are 1 over the number of coins 270 holds, and each pair is at 270's 10 % volatility target.

**What this changes in the accounting, for base and rules alike: each venue's own funding clock.**
- Settlement record where one exists: Binance's settlement-level files in `data/funding_raw` (`python -m apex.cap_switch download`), which carry the switch to 4-hourly and hourly, and Hyperliquid's hourly record in `data/hl/carry`.
- Elsewhere, the day's recorded sum is spread over that day's settlements from `apex/venue_profiles.settlements`, using the symbol's interval from `apex/venue_recorder.interval_of` where recorded. That is today's interval applied to every date, and the profile's default otherwise.
- A position held from one daily close to the next pays the settlements after the first close and up to the second, as `hl_xyz._held_funding` counts them.
- Costs per side are each venue's taker fee from `apex/venue_profiles` (the same numbers as 270's `TAKER_BP`; a test keeps them in step) plus 2 bp of slippage.
- 270's own reading uses daily sums. The base here is 270's rule on the venues' clocks, and every rule is compared with that base.

**The rules** (constants in `apex/cross_venue.py`), each on its own and checked at each daily close:
- `cover_rt`: out once the position's P&L since entry, funding included, reaches two round trips of the four legs. That pays its own way in and out plus X, where X is one more round trip.
- `flip3`: out once the gap (A's latest settled rate less B's, each annualised on its own interval, `venue_profiles.annualised`) has been against the position at 3 settlements in a row. The settlements are counted on the slower leg's clock and must start after entry. At 8 hours that is one day.
- `time14`: out 14 days after entry, whatever the gap says.

After an exit the coin is flat until the first Monday close after it at which 270's rule holds it again, on either side. A closed leg's weight is not handed to the others.

**The control.** As in cluster 277: for each rule, the same number of exits, at held days drawn at random inside the judged dates, 20 draws. The same re-entry applies.

**The bar, on development** (270's crypto dates, 2022-06-01 to 2024-12-31). Each rule against the base at the same size (the base's own leverage applied to both):
- the daily difference has a mean above 0 with t of 2 or more;
- the rule's Sharpe is above the random-exit mean plus 2 sd;
- the difference stays above 0 at double cost.

**The holdout** is 270's, 2025-01-01 to 2026-10-31. A rule's holdout opens once, only for a rule that passed development, and only after 270's `funding_gap` has passed its own development and opened its own holdout. This module checks `reports/cross_venue.json` and `reports/cross_venue_holdouts_opened.txt`. An exit is not a second chance for a trade that failed, and opening these first would read 270's locked dates before 270 does. The dates differ from the two-thirds split asked for on purpose, so that 270's locked period stays locked.

**Known weaknesses.**
- Prices are daily closes, so exits happen only at a close. A day's intraday basis is not seen.
- Where no settlement record exists, only the timing within the day is modelled. The amount is the venue's daily sum.
- `interval_of` knows today's interval only.
- Hyperliquid's record covers the five coins in `data/hl/carry`, as in 270.

**Passing changes nothing traded.** The cross-venue trade has no runner, and any runner or exit is a further registration and the owner's decision.

**One cluster, three trials** (one per rule). Trial count goes to 287.

## 117. `meme_perps`: the carry, trend and weekend-fade families on meme coins only, under meme caps (cluster 288; registered 2026-11-20 before any result existed)

The owner asked for a meme book on Hyperliquid perps for APEX 2.0. Research only: no order path, no sleeve, nothing a stack reads.

**What was already tested here, and is not repeated.** Searched `docs/HL_EDGE.md` for "meme", "kPEPE", "FARTCOIN", "bvol" and "vol". "meme" and "kPEPE" appear nowhere; FARTCOIN, PENGU and PUMP appear only inside cluster 49's list of coins with a spot pair (a spot-perp carry), and FARTCOIN among stuck testnet legs. So no meme-only universe has been tested. What has been tested, always on the 50 largest coins by volume (memes a handful of names among them), with flat 2 or 6 bp slippage and no per-coin cap:
- funding carry: `native_carry` 0.07 Sharpe on development (cluster 38), `binance_carry` 1.25 then 0.69 on its holdout (clusters 41 to 43), `carry_rotation` (49, 50);
- trend: `native_trend` (cluster 42), whose 0.95 came from 2023 when 2 coins were eligible, and which is 0 after;
- the crypto weekend fade: `alt_weekend` (cluster 83), -0.25, cost takes it; `bn_fade` (112) did not replicate the stock-perp fade on Binance; `hl_lottery` (99), which ranks lottery-like coins, failed development at 0.70.
The core book's weekend fade (`hl_xyz.weekend_fade`, `stack_exec.fade_targets`) holds stock perps while the stocks' own market is shut, so it has no meaning on a coin that never closes. It is not reused; the weekend family here is cluster 83's rule restricted to memes. If the main agent judges the top-50 results enough to settle the question, skip this registration: the new content is the meme-only universe, the caps and the liquidity-scaled cost.

**What it tests.** Whether the three families that have worked on the core book earn a net edge on meme perps, where retail lottery demand and crowded funding are concentrated, after meme-specific caps and a cost that rises as liquidity falls, against the same rules on random signs.

**The rule** (`apex/meme_perps.py`; every number is a named constant there):
- **Universe.** Hyperliquid perps in the sector map's meme categories (`data/events/sectors.json`, CoinGecko, key containing "meme"; `kPEPE` is read as PEPE), plus the hand-made list `HAND_MEMES` (made 2026-11-20: kPEPE, FARTCOIN, WIF, POPCAT, kBONK, kSHIB, MEW, BRETT, TRUMP, PENGU, USELESS, PUMP, DOGE, kFLOKI, kNEIRO, GOAT, MOODENG, PNUT, CHILLGUY, TURBO, BOME, PEOPLE, SPX, MELANIA, VINE). If the map is absent the hand list alone is used. A run prints which, and which hand-list names the venue does not list.
- **Daily bars.** `hl_search3.extended_panel` (the repo's Hyperliquid perp loader): close, dollar volume and daily funding.
- **Eligibility each day.** 7-day median of daily dollar volume to the previous close at least $5M, and more than 60 priced days.
- **Carry** (reused: `hl_edge.balanced`, native_carry's signal): short the third paying longs the most 7-day funding, long the third paying shorts most; at least 6 eligible coins or flat; set on Mondays, held to the next Monday.
- **Trend** (reused: `fund/hl_shadow.trend_weights`, direction only): sign of the 20, 60 and 120-day moves in the book's own form; daily.
- **Weekend fade** (reused: `hl_more.weekend_signal`): at Sunday's close long the worst third of Saturday and Sunday's move, short the best, out at Monday's close; at least 6 eligible coins.
- **Sizing.** Inverse 30-day volatility, summed |w| = 1 per family, each coin clipped at 5 %; a third of the book to each family; weights netted by coin; coin cap 5 % and gross cap 1x applied again to the sum. Clipped, not redistributed: with fewer than 20 tradable coins the book sits under 1x.
- **Cost.** `venue_profiles` Hyperliquid taker fee (4.5 bp a side) plus slippage of 2 bp x ($100M / 7-day median volume), between 2 and 30 bp a side; delisting exit and penalty as HL_EDGE 95; funding charged as paid.
- **Periods.** Development 2023-06-13 to 2025-06-30. Holdout 2025-07-01 to 2026-09-30.

**The control.** The same coins, days, spells and sizes with a random sign per spell, for each family (timing, selection and turnover kept, direction not), 30 draws, seed 37. Reported with the one-day-late and double-cost books and each family alone (not gated).

**The bar.** Development: net Sharpe above 0.75, above 0 with entry one day late and at double cost, and above the control's mean plus 2 sd. A pass opens the holdout once (`--open-holdout`, only after a development pass; the file `reports/meme_perps_holdouts_opened.txt` notes a repeat): Sharpe above 0.5, above 0 late and at double cost. A pass earns a forward paper record and a later registration for any traded sleeve; it changes nothing by itself.

**Known weaknesses, stated before the run.** (1) The meme tag is today's: coins that grew into the list are in, coins delisted untagged are out. The control is sign-symmetric, so the remaining bias favours trend. (2) The meme list is short (about 10 to 20 tradable names), so the 5 % cap binds and the book is under-invested; its Sharpe is of a small book. (3) `extended_panel` values volume after the bulk stats end (2026-04-03) as candle volume x (open + close), about twice dollar volume (unverified; not changed, as the loader is shared); the $5M filter is about half as strict there. (4) The slippage curve is an assumption, not a measurement of meme depth: the recorded tape could replace it.

**One cluster.** Trial count goes to 288.

## 118. `vol_premium`: a short 7-day straddle with a 10 % out-of-the-money put, on Binance's BVOL index (a PROXY; cluster 289; registered 2026-11-20 before any result existed)

The owner asked for a volatility-premium and tail-hedge study for APEX 2.0. **This is a proxy, not real option prices.** Every option is a Black-Scholes value (zero rate) at an implied volatility read from Binance's BVOL index (`apex/data/bvol.py`, last reading of each UTC day, BTC and ETH), settled on Binance's daily spot close. There is no skew, no term structure (the index's own horizon is not 7 days and has not been checked), no real bid-ask beyond fixed haircuts, no margin and no mark-to-market between sale and expiry. A pass justifies one thing: paying for Deribit option data and opening an account to run the real test. **It never justifies trading, sizing or wiring anything.** The module prints this on every run.

**What was already tested here, and is not repeated.** Searched `docs/HL_EDGE.md` for "bvol", "vol", "straddle", "short vol". BVOL appears in cluster 109 `vrp_timing` (implied less 30-day realised above its median: hold BTC and ETH long; failed, mostly the long market, control mean 0.50 sd 0.50), cluster 117 `spy_vrp` (the VIX version, failed) and cluster 267 `move_fade` (BVOL over the square root of 365 as the expected daily move, for levels). The idea mill's "volatility" lens only generates hypotheses. Nobody has priced an option structure or sold volatility: the premium is tested here for the first time, and only as a proxy.

**What it tests.** Whether implied volatility, as BVOL reports it, exceeds what BTC and ETH then deliver by more than a hedged seller's costs, in a form (sell the 7-day at-the-money straddle, hedge with a 10 % out-of-the-money put, settle on spot) whose bad days are known.

**The rule** (`apex/vol_premium.py`; every number is a named constant there):
- Each day a seventh of the notional enters (seven weekday tranches, as `hl_angles`), BTC and ETH half each, notional equal to capital, no leverage.
- Sell a 7-day at-the-money straddle (strike = the day's spot close) priced by Black-Scholes at BVOL less 1 vol point (a half-spread). Buy a put struck 10 % below spot at BVOL plus 2 vol points (flat BVOL: no skew in the base case). T = 7/365, zero rate.
- Settle seven days later on the spot close: the straddle pays |S - K|, the put max(0.9 K - S, 0). Result is realised on the settlement day. Opening fee per leg: the Deribit taker rate in `venue_profiles` (5 bp of spot, unverified there) capped at 12.5 % of the leg's price (the published rule as known, unverified).
- The put hedges the downside only. A rise in spot leaves the short call unhedged; the loss is not capped, and the output prints the worst and best weeks and the weeks lost over 5 %.
- Periods: development 2023-06-01 to 2025-06-30 (the BVOL archive starts mid 2023); holdout 2025-07-01 to 2026-09-30.

**The control.** The same trades priced at the 30-day realised volatility to the entry close instead of BVOL (what the same sale earns with no implied-volatility information; it should sit near cost).

**The bar.** Development, all of: net Sharpe above 1.0 on the daily record (annualised at 365); the book less the control has t of 2 or more on weekly sums (the tranches overlap, so daily t would be too large); Sharpe above 0 at double cost (haircuts and fees), with the put priced at BVOL x 1.25 (a stand-in for skew), and priced from the previous day's BVOL; the block-bootstrap 95th-percentile drawdown under 25 % (`hl_edge.report`). A pass opens the holdout once, only after a development pass: Sharpe above 0.5, above 0 at double cost and with the put skew, drawdown gate as before. A pass at either step is a proxy result only (see above).

**Known weaknesses, stated before the run.** Skew makes a real 10 % put cost more than BVOL prices it, which flatters the hedge. The record is realised at expiry, so drawdown and Sharpe look better than the marked book would. BVOL is thinner than Deribit's and may sit at a different horizon. Two years of development is one or two volatility regimes: a short-volatility record is the kind that looks good until the tail arrives, so a high Sharpe here is weak evidence. Notional-equals-capital hides real margin.

**One cluster.** Trial count goes to 289.

## 119. `cap_study`: the mainnet pilot's per-coin cap, measured on history at 25, 10, 7.5, 5, 4 and 3 % (a parameter choice; registered 2026-11-20 before any result was computed)

Code: `apex/cap_study.py` (`python -m apex.cap_study run [--open-holdout]`), tests `tests/test_cap_study.py`. Written in the cloud, which has no data, so nothing has been run on real data.

**Why.** The owner set the pilot's coin cap to 5 % on 2026-11-20 (`mainnet.MAX_COIN`, was 25 %), so that a position stopped 10 % from the mid loses at most 0.5 % of the account (`exch_stops.LEG_LOSS`). He asked whether the cap performs well and which cap is best: "if it's not what I can lose then we could probably go up a little bit". A tighter cap bounds one coin's loss but clips the carry book's largest legs and can leave the book under its 2x gross.

**What it tests.** Which per-coin cap the `stack_core` mainnet book should run, judged by the loss one coin can cause and the book's drawdown. It is a parameter choice on a book that already has a registered record (HL_EDGE 109), not a new signal.

**The rule (the book, unchanged; only `max_coin` varies).** One decision a day at the daily close, as `mainnet.run_kwargs` builds the "stack_core" runner:
- **Carry.** hl_core's carry targets: `fund/hl_shadow.carry_weights` (Binance funding over the last 7 days, known one day late; top and bottom third of the 50 largest; inverse volatility; Mondays). They are scaled by `hl_shadow.sleeve_scale` (10 % vol on the sleeve's own causal 90-day record), written as `core_targets` writes the file and doubled by `stack_exec.stack_targets`. The carry leg is then multiplied by `MAINNET_CORE_CARRY_MULT` 3.0 times the drawdown throttle (`dynamic.throttle`'s rule, x max(0, 1 - drawdown / 25 %), on the book's own simulated equity).
- **Trend.** `bayes_band` at `CORE_BAND_WEIGHT` 0.25, sized as `estate_shadow.bayes_band_extras` does. Weights come from `estate_shadow.bayes_band_book` at each day's last complete 4h bar, and `stack_exec.net_caps` cuts them.
- **No hedge. No weekend fade.** The fade is left out as the question defines the book. Its builder legs open on mainnet only with the builder switch on.
- **Limits.** `desk/risk.review` itself, with `RiskLimits(max_gross=2.0, max_coin=<cap>, max_turnover=4.0)`. Each coin is clipped to the cap, then the book is scaled down to 2x gross. A cycle over 4x turnover is held.
- **Accounting.** A weight decided at day t's close earns day t+1's close-to-close return less its Hyperliquid funding. Costs are 4.5 bp taker plus 2 bp (the 10 largest) or 6 bp (the rest) a side, on the change from the drifted weights. A coin whose price stops is closed at its last price plus 6 bp.
- **Data.** `hl_search3.extended_panel` (Hyperliquid daily close, volume and funding), `hl_edge.binance_funding` (data/universe) for the signal, data/hl/d1 for daily open, high and low, and Binance 1h bars in data/lab/build and data/lab/y2026 for bayes_band.

**Reported for each cap** (development, and the holdout once it is opened):
- annual return (CAGR), Sharpe (365), max drawdown;
- worst day and worst 7-day run;
- the largest single-coin day loss as a share of the account;
- exchange stops at 10 % from the previous close: fires, the loss at the fills, and the net against holding to the close less a round trip. Also stops by weight, `exch_stops.weighted_pcts`' rule;
- average gross after and before clipping, turnover, and days throttled;
- whether the pilot's 10 % drawdown and 3 % day stops would have fired;
- the 10 %-stop loss per position implied by the cap (cap x 10 %).

**The control.** The same book with no coin cap (only the 2x gross cap; stack_max's 125 % coin cap never binds). It is reported beside the caps and is not a candidate.

**The bar.** On development, choose the largest cap whose worst single-coin day loss is under 1 % of the account and whose max drawdown is within the pilot's 10 % limit (`mainnet.DEFAULTS["max_dd"]`). If none passes, none is chosen, and the holdout stays locked.

**The holdout.**
- Development is 2024-02-01 to 2025-11-10, the first two-thirds of the common dates (649 of 973 days). It starts a month after data/lab/build's first bar, so bayes_band is warm, and ends at hl_search3.CORE_END, the last day of the Binance funding file. The holdout is 2025-11-11 to 2026-09-30 (324 days).
- A development run truncates every input at 2025-11-10, so it reads nothing of the holdout.
- `--open-holdout` opens it once, only for a chosen cap, and notes it in `reports/cap_study_holdouts_opened.txt`. The replay runs from 2024-02-01 so the throttle's path is continuous, and the holdout is scored on its own dates from a fresh peak.
- The chosen cap is confirmed if it meets the same two conditions on the holdout. Every cap's holdout row is printed, but only the chosen cap's row decides. No cap is re-picked on the holdout.

**Known weaknesses, stated before the run.**
- One decision a day. Live passes run hourly, and bayes_band is replayed at its daily-close weight, not traded on every 4h bar.
- The Executioner's 0.3 % no-trade band, the $10 minimum and the funding stop are not modelled, so turnover is an upper bound.
- Stops are anchored at the previous close, whereas live sets them at the mid and moves them after 2.5 %. They fill at the trigger or a worse open, and slippage beyond that is not modelled.
- Volume after the bulk stats end (2026-04-03) is candle volume x (open + close), as `meme_perps` notes. The carry universe's floor is therefore looser on the holdout.
- The carry's coin list is not limited to the premium-collection list (`carry_universes`).
- Missing funding is read as 0.
- bayes_band's signal comes from Binance bars, while live it comes from Hyperliquid 1h bars (cluster 236 compared the two).
- The pilot's account stops are reported, not applied, so a drawdown past 10 % is shown, not cut.

**Passing changes nothing traded.** A confirmed cap is a recommendation to the owner, who sets `mainnet.MAX_COIN`. If the cap goes above 5 %, `exch_stop_by_weight` keeps a leg's stop loss at 0.5 % only down to the 10 % floor (`PCT_MIN`). A larger leg is named in `over_leg_loss` and can lose cap x 10 %.

**One cluster, one trial** (a parameter choice among six caps). Trial count goes to 290.

## 120. `factor_loop`: a model proposes factor formulas, cluster 266's harness scores them, the scores go back (cluster 291 for its first round, registered 2026-11-20 before any of it was run)

Code: `apex/factor_loop.py`, tests `tests/test_factor_loop.py`. Written in the cloud, which has no data and no network, so nothing has been run against real prices and no model has been called.

**What was done before.** Cluster 266 (`factor_zoo`, section 98) scored the vendored libraries' fixed formulas on the Binance perp universe. The idea mill (`apex/idea_mill.py`) proposes strategy ideas in words and runs no test. Neither lets a model write a formula, see how it scored and write a better one. This is the loop Microsoft's RD-Agent runs, on APEX's own harness. It is not a second pass at 266: no vendored formula is re-scored, and 266 keeps its verdict.

**What it tests.** Whether a model that sees only development scores can propose formulas that clear the same bar as the vendored libraries, after paying for every formula it tried.

**The rule** (`apex/factor_loop.py`, every number a named constant there):
- **Proposer.** The idea mill's client (abliteration.ai, key from `idea_mill._key()`, never printed or logged). Each round asks for N factors (default 8, at most 12) as `{name, expr}`. At most 4 rounds (`MAX_ROUNDS`; a larger request is cut to 4). The brief holds formulas and development Sharpe figures only: no position, wallet, key or holdout figure. Rounds after the first send the 8 best and 3 worst scored formulas and the last refusals, and ask the model to mutate the best.
- **Language.** A formula is parsed with `ast.parse(mode="eval")`, checked against a node whitelist (BinOp + - * /, unary minus, Call, Name, numeric Constant), a column whitelist (open, high, low, close, volume, funding, and oi only if cached daily open interest exists) and an operator whitelist (`ts_mean`, `ts_std`, `ts_rank`, `delta`, `rank`, `zscore`, `corr`, `log`, `abs`, `sign`), then evaluated by a walker over those nodes. There is no eval, exec, compile or getattr. Windows are whole-number literals, 2 to 60 (`delta` from 1, so a formula cannot read the future); at most 240 characters, 60 nodes, depth 9. Operators are the vendored `apex/vendor/vibe_zoo/base.py` functions that the alpha101 files call; `log`, `abs`, `sign` are numpy's as those files use them (`zscore` is base's own and alpha101 does not call it).
- **Harness.** Cluster 266's, unchanged: `factor_zoo.sized` (long the top third and short the bottom third of the 50 most traded perps, inverse volatility, costs and funding as cluster 57, the book at 10 % volatility), development 2022-03-01 to 2024-12-31. The panel is cut at that date before any formula sees it. Every factor rebalances every 5 days (the model does not choose a horizon).
- **Pass, in development.** Sharpe above 0.75, still above zero one day late and at double cost, the random-signal control at or below zero, the firm's gates with the deflated Sharpe, and the Bonferroni test below.

**Trials and the multiple-testing correction.**
- A factor is a trial when it reaches the harness (scored, under 200 days of returns, or failed while evaluated). A formula refused as text, or a repeat of one already tried (compared after `ast.unparse`), never ran and is not counted.
- Each round is **one cluster** with its own line in the report (`clusters`: factors scored that round, the running count, the best formula). Its deflated Sharpe uses `FIRM_TRIALS` plus **every factor scored so far in the run**, this round's and the earlier rounds', since a round mutates the last one's best and the rounds are not independent.
- **Bonferroni** on the same count: a factor's one-sided p for a positive daily mean must be under 0.05 over the factors scored in the run.
- The final verdict recomputes both at the final count, so a factor is judged at the count it earned after the last round. The run adds `rounds_run` clusters to the cluster count and `factors_scored` to the trial count used by the deflated Sharpe; the main agent should raise both by what `reports/factor_loop.json` records (`rounds_run`, `factors_scored`, `trials_counted`).

**The control.** The same random-signal placebo as 266 (30 seeded draws on the same book and rebalance days). A pass needs the factor above a random signal's Sharpe, which 266 states as the control at or below zero.

**The bar.** As above. Reported and never gated: the factor's maximum drawdown and PSR.

**The holdout.** 2025-01-01 to 2026-09-30, locked. `--open-holdout` opens it **once, for the one passing factor with the highest development deflated Sharpe, and for nothing else**; it refuses when nothing passed, and it refuses a second opening under this registration. The opening is recorded in `reports/factor_loop_holdout_opened.txt` before the holdout is read. Survival is 266's: Sharpe above 0.5, above zero one day late and at double cost. A second run of the loop on fresh model replies needs its own registration (the first run's factors stay in the trial count) and its own holdout decision; this registration does not authorise it.

**Known weaknesses.** A model with no memory of the holdout can still reproduce well-known factors it has seen published, so a pass is a reason to look, not an edge. Development reuse across rounds is what the count pays for, and a large count may leave nothing able to pass, which is a valid result. Open interest only enters if daily Binance metrics are cached under `data/metrics/`; otherwise the prompt does not offer it.

**Passing changes nothing traded.** A holdout survivor earns a paper registration, and any order path is the owner's decision. One cluster per round.

The firm count rises by the factors each round scores, recorded under this section after each run (none scored yet).

## 121. `llm_desk`: a daily LLM call per top coin, scored forward against a random call (cluster 292, registered 2026-11-20 before any call exists)

Code: `apex/llm_desk.py`, tests `tests/test_llm_desk.py`. Written in the cloud, which has no data and no network, so no call has been made and nothing here has been run against real prices.

**What was done before.** Cluster 36 (the committee, `apex/fund/committee.py`) scores LLM roles on 1, 4 and 24 hour calls and is its own set of trials; it is not read or changed here. `apex/fwd_desk.py` scores forward sources (wallet, model, learner, declared, fresh, vault) on one grid. The plan's line for TradingAgents is: "daily calls join fwd_desk as a forward-scored source, never as the trader." This is that source. It is one model (the idea mill's abliteration model) giving one daily call per coin, not a role set, so it adds no committee roles.

**What it tests.** Whether a model given a compact factual brief per coin, once a day, calls the direction over the next 1 to 7 days better than a random call that abstains as often as it does.

**The rule** (`apex/llm_desk.py`, every number a named constant there):
- **When.** Once a day, recorded between 01:00 and 04:00 UTC (`RECORD_FROM_H`, `RECORD_TO_H`). A day missed is skipped, never filled in later.
- **Who.** The 10 most traded Binance USDT perps by mean quote volume over the 30 days to the last finished day, stablecoins out.
- **Brief** (numbers and event types only, no free text, nothing after the last finished day): that coin's last 30 daily returns in percent, its daily funding in basis points, its open-interest change over 7 and 30 days if daily open interest is cached, and its events from `state/shocks` in the last 7 days (type, size, unit, hours ago). It holds no position, return of ours, key or holdout.
- **Reply.** One JSON object: `call` (long, short or flat), `confidence` (0 to 1), `reason` (one line, at most 200 characters). Validated strictly: exactly those three keys, lower-case call, a real number for confidence, a single-line reason; one code fence round the object is tolerated and nothing else. A bad reply or a network error is recorded as `invalid` and **not retried**.
- **Record.** Appended to `state/llm_desk/calls.jsonl` with `recorded_at`, the day of data it saw (`asof`) and the entry close, before any later bar exists. Append-only, each line carries the hash of the one before it (`chain_ok`), one line per coin and day.
- **Control.** Drawn in the same line at record time: flat where the model is flat, otherwise long or short by the first byte of SHA-256 of the coin and day. It abstains exactly as often as the model.
- **Score.** At 1, 3 and 7 days after `asof`, on the daily close: the signed return of each directional call and of its control; the paired figure is the model's less the control's, so cost cancels (the model's mean net of 13 bp is shown beside it). Flat calls earn nothing and are not in the paired figure. For 3 and 7 days only calls at least that many days apart count, so one move is not counted twice. The call is one hour older than its entry price (the 00:00 close), a move the model never saw; it is the same for the control.
- **It never trades and nothing reads it as a signal.** No order, size, limit or weight exists in the module; its only readers are its own score and fwd_desk's.

**The bar** (forward only; no backtest, because the model has read the past): per coin and horizon, after **60 directional non-overlapping calls**, the paired mean above 0 with **t of 2 or more**. At 1 day that is about 60 trading days of calls for a coin the model rarely passes on; at 3 and 7 days it is 6 and 14 months.

**One cluster.** All coins and horizons are one cluster, the model and its prompt one trial. A re-worded prompt or a different model is a new trial. The per-coin, per-horizon table is 30 looks at t 2, which by chance alone will show about one clearing cell (30 times 0.023); the score file reports `cells_clearing` of `cells_total` so a single cell is read against that. The verdict that counts is the pooled one: the paired figure over all coins at 1 day, one test; the main agent should read cells as descriptive until that pooled figure clears 2.

**The holdout.** There is none to lock: every call is forward. The record is the evidence and the chain is its audit.

**Known weaknesses.** The model may remember prices; this scores only calls made before the outcome, which is the point. The brief carries funding and returns the model may overweight. A model that is flat on most days will have few directional calls and a long road to 60. Open interest and shocks are optional inputs and absent until their recorders exist on the PC. Daily bars are Binance's archive, which lags, so the 1-day outcome appears two to three days after the call.

**Passing changes nothing traded.** A pass earns a paper registration and a read by the owner. One cluster.

Trial count goes to 291.

## 122. `maker_46_243`: maker versions of clusters 46 and 243 on the recorded tape (cluster 293, registered 2026-11-20 before any of it was run)

Status: DRAFT. Nothing has been run: this worktree has no tape. `apex/maker_46_243.py` is a skeleton with tests on synthetic tapes.

## Can the tape support it?

Yes for the fill model, partly for the rules. The recorded tape (apex/hl_recorder.py: trades with the aggressor's side, best bid and offer at most once a second with sizes, 20
levels of depth every 10 s, funding and open interest) is what `apex/maker_exec.py` (cluster 251) already uses to fill resting orders, with conservative rules (back of the queue,
queue shrinks only by trades at the price, cancellations never credited, through-volume size-limited, drift while waiting charged, unfilled part crossed at a deadline).

What is missing, and why it limits the verdict and not the build:
1. **No cancellations or order-level queue** in the tape, so the queue ahead is pessimistic and fill rates are lower bounds. Conservative, but it understates passive fills.
2. **No fill of ours to check the model against.** maker_exec checks taker slippage against real testnet fills only. Nothing proves the maker fills.
3. **Cluster 46's other leg is Binance**, which is not on the tape and is not an execution venue here. Only the Hyperliquid leg can be a maker order; the Binance leg stays a taker order
   at the 5 bp plus slippage the cluster charged. So the best case for 46 is the Hyperliquid share of its cost.
4. **Events are few.** 243 trades only after a BTC hourly move above 2 or 3 sd (about 1 to 5 % of hours): eight weeks (1,344 hours) is roughly 13 to 60 trigger times at k=2 and fewer at 3.
   46 enters at most a few pairs a week. The registered minimum is 30 decision times, and the verdict stays TOO LITTLE until the tape has them.
5. **Coin coverage unknown from here.** The tape holds the top 30 perps plus what the book holds plus the top 80 builder markets; 243's 20 lab coins may not all be in it
   (docs/pending/ledger2_wiring.md section 4 suggests the recorder change). `tape_ready` names the missing coins.
6. **Tape length:** a verdict needs 8 weeks (56 days) of tape, i.e. from 2027-01 at the earliest, the same date as the Throne hft_wrapper test.

## What it tests

Whether replacing the taker orders of two rules that were positive before cost and negative after it with resting orders (as maker_exec's policies B, C, D cost them) saves enough per
dollar traded to cover each rule's whole after-cost deficit, with the signal and the sizing unchanged.

## The rule (nothing new in the signal)

- **243:** the variant `reports/lead_lag_243.json` chose on build (read `chosen`; no new grid, no new k or H), orders from `apex.maker_46_243.events_243` (decision at the bar's close,
  same sizing, hold and replacement as apex/lead_lag.py). Each change of an alt's weight is one order, sent at the decision time.
- **46:** `tradfi_fund`'s own entries and exits (enter at an absolute 3-day mean gap of 30 %/yr, leave under 10 % or on a flip, at most 10 pairs, 10 % of capital per side) on the
  Hyperliquid leg only, as `to_orders` legs (time, coin, side, usd, mid). The Binance leg is costed as the cluster did.
- **Execution:** policies B (post-only at the touch, re-quote each minute, cross after 5 min), C (cross after 15 min) and D (one tick inside when the spread is over 2 ticks, cross after 5 min),
  exactly as maker_exec registered them. The policy is chosen on the tape recorded BEFORE the registration date; the held figure is the chosen policy once on the tape recorded after it.

## The control

The same coins, sides and sizes at 200 random times drawn from the same hours of day, costed the same way. The signal's orders come right after a large BTC move or a funding event, when
passive fills are most adverse; the control says how much of any saving is just the average maker saving on that coin. A saving that is no better than the control's is not the rule's.

## The bar

PASS needs all of: at least 56 days of tape after registration, at least 30 decision times (an order list sent together is one observation; the error is over decision times, `saving()`),
and the chosen policy's saving against crossing, less two standard errors, times the rule's annual turnover as a multiple of equity, covering the rule's whole deficit:
- 46: holdout deficit 9.6 - 7.7 = 1.9 %/yr of equity (HL_EDGE clusters 46 to 48), of which only the Hyperliquid leg's cost can move;
- 243: the net-of-cost shortfall in `reports/lead_lag_243.json` at 4.5 bp a side.
and also that the saving beats the control above. Short of that: FAIL, or TOO LITTLE while the tape is short. A pass says the rule is worth a forward paper book with resting orders
and nothing more; it does not say it makes money.
Expectation, stated now so it is not read into the result later: for 46 the Hyperliquid leg is about 4.5 bp plus slippage of a round trip of roughly 19 to 23 bp over both venues, so even
a full saving leaves most of the deficit; this is likely to fail. The test is cheap because the tape is already recorded.

## The holdout

Forward only: the tape recorded after the registration date. The tape before it may be used to check plumbing and to choose the policy among B, C, D, and for nothing else. No rule
parameter is changed.

## One cluster

One trial cluster covering both rules and the three policies (policy chosen on the pre-registration tape, so one held figure per rule).

Trial count goes to 292.

### Autopsy of the failed clusters, 2026-11-20 (amendments; same rules fixed, no new trial)

For the main agent to merge, one amendment per affected cluster. Each is the registered rule with a bug removed, so **none adds to the trial
count**. Nothing here moves a bar, a threshold, a date or a holdout. Written in the cloud, which has no data: no figure below was re-run.

## Amendment to cluster 241, `hour_season` (ESTATE_LEDGER task 24; module apex/hour_season.py)

**The bug.** Funding was counted at the wrong interval. `bar_funding` charged a held bar only when it ended at 00, 08 or 16 UTC. Binance runs
many perps on 4-hour or 1-hour funding, as `apex/venue_profiles.py` now records (venue default 8 h, "some symbols 4h/1h"). On those coins a
long held over a bar ending at 04, 12 or 20 UTC (or any hour, on a 1-hour coin) paid nothing, and a short received nothing, although the
settlement is in the coin's own record (`bayes_v2.funding`, per settlement). The `funding_covered` share was measured on the same 8-hour grid.
BTC and ETH settle every 8 hours, so the BTC and ETH books are unchanged. Only the basket book (31 build coins, 14 test coins, 20 in 2026)
could change, and only on its 4-hour and 1-hour coins.

**The fix.** `hour_season.settles_at`: a bar ends at a settlement when it ends on the 8-hour grid (a missing rate there stays unknown, as
before) or at any time the coin's record shows a settlement. `bar_funding` and the coverage share both use it. The learned hours do not
change: `learn` reads returns only. A `--dev-only` mode learns on build and scores test (2020-23) only, so 2026 is not read again.

**The test.** `tests/test_hour_season.py`: `test_four_hour_coin_pays_the_04_settlement` and
`test_one_hour_coin_pays_every_held_hour_and_short_receives` fail on the code before the fix (cost only, no funding) and pass after it;
`test_eight_hour_coin_unchanged_by_the_fix` shows an 8-hour coin is charged exactly as before; `test_dev_only_rerun_never_reads_2026` shows
the rerun reads build and test only.

**The verdict.** Reopened for the development rerun only: `python -m apex.hour_season --dev-only` (research job `hour_season_autopsy`),
reported in `reports/hour_season_241_autopsy_dev.json`. The 2026 period was read with the original result and stays as recorded. The
registered pass needs test and 2026 both, so a development pass on the rerun cannot by itself change the cluster's FAIL: it would only say
the basket's test-period figure was mis-stated. Expected sign: the basket's long hours pay more funding on 4-hour coins in a market that
mostly pays longs, so the rerun most likely confirms the FAIL. No trial count change.

## Amendment to clusters 99, 101, 104 and 142 (holdout figures only), and to the known weaknesses of 117 and 119

**The bug.** A unit error at the seam of `hl_search3.extended_panel`, the loader of every "this venue's coins" book. After the bulk statistics
end (2026-04-03, `hl_edge.BULK_END`), daily dollar volume came from candles as `v x (open + close)`, which is twice `v x price`. Every other
reader in the repo takes candle dollars as `v x c` (`hl_xyz.load`, `hl_search3.venue_volume`, `hl_cross.tf_load`), and nothing showed that the
bulk file counts both sides. So unless the bulk file double counts, every $1M floor (`hl_edge.universe`) was half as strict after the seam,
the 10-largest slippage tier and the top-50 or top-100 lists mixed two scales inside the 30-day mean that straddles it, and `hl_amihud` and
`hl_turnover` read a jump. `meme_perps` (117) and `cap_study` (119) wrote this down as a known weakness, "unverified; not changed, as the loader
is shared".

**The fix.** Candle dollars are `v x c`, then put on the bulk file's own scale by `seam_scale`: the median ratio of bulk to candle dollars
over the last 90 days the two overlap (clipped to 0.25 to 4; 1.0 if they never overlap). If the bulk file does count both sides the measured
ratio is about 2 and nothing jumps either way. The scale is measured, not assumed.

**The test.** `tests/test_hl_search3_seam.py`: `test_volume_has_no_jump_at_the_seam[1.0]` fails on the code before the fix (the 30 days
after the seam read about twice the 30 days before) and passes after it; `[2.0]` passes on both, which is the case the old formula
happened to fit; `test_seam_scale_falls_back_to_one_without_overlap` covers the fallback.

**The verdicts.** No development period of a failed cluster reaches the seam: every `HL_DEV` ends 2025-06-30 and `XC_DEV_END` is the same.
So there is no development rerun to make; the dev figures in sections 15 to 29 are unchanged by construction. The holdouts of 99 (`hl_low_vol`),
101 (`hl_resid_mom`), 104 (`hl_pool`), 142 (`hl_trend100`, 0.48 against its 0.5 bar), 89 and 90 (`x_carry`, `x_carry_all`) run past the seam,
were each opened once, and are not reopened: by the registry's rule a second look after a fix is not new evidence. Written beside each: "its
holdout's last six months used a looser volume floor; not re-read". For 117 and 119, which have not run, the weakness is withdrawn: they read
the corrected loader from their first run. No trial count change.

## Checked and not changed (no amendment; written so the next audit does not repeat them)

1. **The long-side control (`hl_more.random_spells`) places each coin's spells apart**, so BTC and ETH, which the timing books hold
   together, are not held together in the control, and spells may overlap. Simulated in the cloud on a correlated pair with no-skill
   spells, 120 paths of 30 controls: the control's mean equals the rule's (0.415 against 0.407) and a no-skill rule clears mean + 2 sd 5 %
   of the time. So the control is if anything lenient, and it did not wrongly fail `stable_flow` (95), `vrp_timing` (109), `etf_flow`
   (202) or `absorb_low` (209).
2. **`overnight` (63) uses fixed UTC hours, 20:00 to 12:00**, which match the US cash close only in summer: from November to March the first
   hour is still a cash-session hour. The registration fixed those UTC hours, so this is the rule as registered, not a code fault. A
   DST-aware window would be a new rule and a new trial; on a development Sharpe of -0.55 against 0.99 held it is not proposed.
3. **Outside HL_EDGE's numbering.** `apex/edges.py funding_clock` (MASTER_PLAN, before cluster 37) reads "hot" funding as more than 1 bp a
   settlement and trades the 00/08/16 hours only, so on 4-hour coins its threshold is twice as loose and half the settlements are missing.
   Its verdict (49 times daily turnover) does not rest on that. `fund/hl_shadow.rebuild_funding` (the live `hl_core` signal's same-day
   estimate) uses the 8-hour formula on every coin, as its docstring says (0.72 to 0.85 tracking on 4-hour coins); that is a running
   book's documented approximation, not a failed verdict.
4. **`vol_band` (249) failed on max drawdown, -20.3 % against -19.6 %.** Its scaler `median / variance` is not normalised, so its mean
   is above 1 and the scaled book carries more average risk; the drawdown check compares books at different risk. That is how the bar was
   registered, so it stands. New angle 9 is the matched version, as a new trial.
5. **`leg_exits` (277, 279) random-exit control**: draws that land on a day already flat are skipped, so the control makes fewer exits
   than the rule. That makes the control closer to the held book, not easier; every rule failed first on its own negative daily difference.
6. **`hl_flow.window_book` (189)** counts a funding stamp at either end of the window; with 6-hour windows at most one can fall inside,
   and BTC and ETH settle every 8 hours, so it is right for the two coins it trades.
7. Shared engines read for sign, timing, units, annualisation and splits with nothing found: `hl_edge.xs_book`/`report`/`balanced`,
   `hl_multi._net`/`weights`, `broad.eligible`/`run`, `portfolio.vol_target`/`risk_parity`, `backtest.metrics`, `hl_more.spike_weights`,
   `hl_angles.hl_weights`/`hl_net`, `hl_pool.stagger_weights`/`trade_slowly`/`har_signal`, `hl_xyz` (fade, carry, gaps, premium,
   overnight), `hl_cross` (`xc_book`, `tf_book`, `tff_book`), `hl_wallets.daily_book`, `hl_term.spread_return`. Funding is charged to
   longs when positive everywhere; costs are in bp times 1e-4 once per unit traded; Sharpe uses 365 on daily crypto and 252 on ETF sessions.

### Amendment to sections 85 and 109 (owner's decisions, 2026-11-20): the mainnet pilot's per-coin cap and its exchange stops

The owner: "one position shouldn't stop at -3 % of the whole account" and, choosing the per-coin cap, "yes it's good". `apex/live/mainnet.py`
MAX_COIN is 0.05 of the book (was 0.25): at the nearest exchange stop allowed (10 %, exch_stops.PCT_MIN) a coin at the cap loses at most
0.5 % of the account. state/mainnet/config.json carries exch_stop_by_weight true and exch_stop_leg_loss 0.005: each leg's stop is placed
so a triggered stop loses at most 0.5 % of the book, never wider than exch_stop_pct (20 %) and never nearer than 10 %; a leg too big for that
is named (over_leg_loss). On the stack_core weights of 2026-11-20 scaled to the pilot's 2x gross, the 5 % cap clips 22 of 40 legs and leaves
about 1.5x gross. The owner asked whether a larger cap would do as well with acceptable loss: section 119 (`cap_study`) measures 25, 10, 7.5, 5,
4 and 3 % on history; any change from 5 % is the owner's, on its result. Mainnet is not armed. No trial count change.

## 123. `rebalance_clock`: cluster 241's hour-of-day drift used only to time orders the stack sends anyway (cluster 294; registered 2026-11-20 before any run)

Draft: docs/pending/autopsy_new.md idea 6. Code: `apex/rebalance_clock.py`, tests `tests/test_rebalance_clock.py`. Nothing has been run: the cloud has no data.

**What it tests.** Whether `hour_season`'s learned hourly drift (cluster 241: a late-US drift of 4 to 8 bp on BTC and ETH, under one round trip, so it failed as a trade) saves money when it only chooses the hour at which an order that would be sent anyway goes out. A timer adds no round trip: the order pays its side whether it goes now or later.

**The rule.**
- Learned once on build (`data/lab/build`, 2024-01 to 2025-12) by `hour_season.learn`: the mean next-open-to-next-open return of each UTC hour. BTC and ETH use their own books; every other coin uses the basket's, since cluster 241 learned and traded only those three books. Learning reads returns only, so the 2026-11-20 funding fix does not move the hours; it moves the funding charged while an order waits (below). Never refitted.
- The decision is the stack's daily close, 00:00 UTC. The window is the six hourly opens from the decision hour, offsets 0 (send now) to 5 hours. The learned drift ahead of offset k is the sum of the learned means of hours 0 to k-1. A net buy goes at the offset with the lowest drift ahead, a net sell at the highest; ties go to the earliest hour, so with no drift the order goes now.
- **The orders (tightened from the draft).** The draft says "stack_max's daily turnover by coin" on 2020-23, but stack_max has no record before 2023 and most of its sleeves trade coins that are not in `data/lab/test`. Its bayes_band sleeve (cluster 234, `estate_shadow.bayes_band_extras`) is the one stack_max sleeve whose rule runs on exactly these 1-hour files. So the orders are each coin's daily change of bayes_band's weight (`bayes_band_audit.weights`, base design, mean of the 30/60/120 lengths) read at the 4-hour close at 00:00 UTC. The size of each order is its dollars as a share of the coin's slot.
- **Measured** on 1-hour Binance bars as implementation shortfall against sending at the decision hour, per order: side x (open at offset k / open at the decision - 1), less the funding the order's position would have paid while it waited (side x the sum of `hour_season.bar_funding` over the bars waited, which settles 4-hour and 1-hour coins at their own hours), plus 4.5 bp a side (`hour_season.SIDE_BP`), charged to the rule and to the send-now baseline alike. Saving = baseline shortfall less the rule's, in bp per dollar traded (dollar-weighted). An order whose six opens are not all present is dropped from the rule and the control alike, and the count is reported.

**The control.** The same orders, sizes, costs and funding, each sent at a random offset drawn uniformly from the same six hours, 200 draws (seed 6241).

**The bar on development**, test (`data/lab/test`, 14 coins, 2020-01 to 2023-12), all of:
- a saving of at least 1 bp per dollar traded;
- t of 3 or more, on the daily dollar-weighted saving over the days with orders;
- above the random-hour control's 95th percentile. *Added here: the draft names the control but not its role in the bar; it is a further condition, so nothing is loosened.*

**The holdout, locked.** 2026 (`data/lab/y2026`, 20 coins, scored from 2026-01-01 with build's last three months as warm-up, as `strat_lab.load_scored`). Opened once, and only after development passed (`python -m apex.rebalance_clock run --open-holdout`; the code refuses otherwise and records each opening in `reports/rebalance_clock_holdouts_opened.txt`). Bar there: saving above zero per dollar traded. **Not a clean holdout:** cluster 241 read each hour's 2026 mean when it was judged. The rule here was not chosen on 2026, but a pass there is weaker than a clean one.

**What a pass earns.** A paper runner beside the live one that delays its orders by this clock, registered as its own entry. No live order waits on this result.

**Known weaknesses, stated before the run.** The orders are one sleeve's, not the whole stack's, so the saving per dollar may differ on carry and the fade. Fills are at the hourly open with no impact from waiting. The drift was learned on 2024-25 and is the same every day of the week. Implementation shortfall here is measured over the window only: the different number of units bought at the later price is not carried forward.

**One cluster.** One trial. The main agent merges this, assigns the cluster number and raises the trial count by one.

Writes `reports/rebalance_clock_<time>.json`. Data on the PC: `data/lab/build`, `data/lab/test`, `data/lab/y2026` (1-hour Binance bars), `data/funding_early` and `data/funding` (Binance funding, as `bayes_v2.funding` reads them).

Trial count goes to 293.

## 124. `statarb_band`: cluster 87's slow statarb with cluster 190's no-trade band (cluster 295; registered 2026-11-20 before any run)

Draft: docs/pending/autopsy_new.md idea 7. Code: `apex/statarb_band.py`, tests `tests/test_statarb_band.py`. Nothing has been run: the cloud has no data. **Chosen after seeing 87's near miss** (development Sharpe exactly 0.75 against a bar of "above 0.75"), and written as such.

**What it tests.** Whether two cost cuts that each worked, combined on the one signal with a real return before cost, carry it past its bar. `pca_statarb` (76) made 1.21 before cost and 0.30 after, on 20,939 trades. `statarb_slow` (87) traded it a quarter of the way each day and reached 0.75 (1.23 before cost). The no-trade band (`net_band`, 190) passed on the netted book by skipping small trades.

**The rule.** Nothing new in the signal, and every piece is the module that ran it:
- Score: cluster 76's s-score (`hl_quant.s_scores`, 60 days, five components removed, 10-day time constant), read through `hl_pool`'s cache so it is the score 87 traded. Sides: `hl_quant.statarb_sides` (short above +1.25, long below -1.25, out inside 0.5 or when the score is lost). Target: `hl_quant.statarb_weights` (equal risk a side, flat with under 3 a side). Glide: `hl_pool.statarb_slow`, a quarter of the way each close, a coin with no price tomorrow closed in full. That is 87 exactly.
- Band: `hl_turnover.band_path` at `BAND_NARROW`, 0.25 % of capital: a coin moves only when its target is more than 0.25 % of capital from what it holds, and then all the way to the target; a target of zero always trades.
- **The joint (tightened from the draft).** 87 is sized by scaling its daily return to 10 % volatility (`portfolio.vol_target`), so its positions in capital are the glide weights times that day's scale. The band is in capital, so it applies there: each close's capital target is the glide weight times the scale `vol_target` sets for the next day, read from `vol_target`'s own output for 87's standard-cost record (it uses the record through that close, so it is known then). The banded book is not scaled again; it is charged for everything it trades, re-sizing included, which 87's return scaling never charged. A stress (late, double cost) changes the costs or the timing, never the size rule.
- Costs and funding: `hl_multi._net`, 5 bp taker plus 2, 5 or 10 bp of slippage by liquidity rank, funding as paid, on Binance's long record (`broad.load_universe`, the 50 most liquid).

**The control.** As 87's: random side at each entry (`statarb_sides` with a generator), 20 runs from one generator seeded 85, through the same glide, the same scale rule (each control sized from its own record) and the same band.

**The bar on development, 2022-03-01 to 2024-12-31**, all of:
- 87's neutral bar (`hl_more.passes_neutral`): Sharpe above 0.75, one day late positive, double cost positive, control mean at or below zero;
- above 87's recorded 0.75 (the draft's "must beat 87's 0.75");
- *added here, a further condition:* above 87 recomputed on these dates two ways, as scored (`hl_pool._sized_w`) and on this module's accounting (glide and scale, no band), so any gain is the band's and not the change of accounting.

**The holdout, locked.** 2025-01-01 to 2026-09-30, never opened for 76 or 87. Opened once, only after development passed (`python -m apex.statarb_band run --open-holdout`; the code refuses otherwise and records each opening in `reports/statarb_band_holdouts_opened.txt`). Bar there: 87's holdout bar (`hl_more.survives`: Sharpe above 0.5, late and double cost positive) and, *added here*, above the glide without the band on the same dates. A survivor earns a forward paper book, nothing more.

**Known weaknesses, stated before the run.** 76, 87 and 190 together have been read on these development dates, and this combination was chosen after 87 missed by nothing, so a development pass is weak; the holdout is the test. 190's own gain was mostly unexplained price return, not the cost saving it was meant to give (HL_EDGE section 28); the same may happen here. Reported beside the verdict: before-cost Sharpe, turnover a year against the glide's, the random-side mean, sd and best.

**One cluster.** One trial. The main agent merges this, assigns the cluster number and raises the trial count by one.

Writes `reports/statarb_band_<time>.json`. Data on the PC: `data/universe/*.parquet` (Binance perps, close, quote volume and funding, as `broad.load_universe` reads them) and the cache `data/hl/quant/s_scores.parquet` (made by `hl_pool`; made here if absent).

Trial count goes to 294.

## 125. `lockup_short`: the unlock effect moved to equities on `xyz` (cluster 296; registered 2026-11-20 before any run)

Draft: docs/pending/autopsy_new.md idea 8. Code: `apex/lockup_short.py`, tests `tests/test_lockup_short.py`, event table `docs/lockup_short_events.csv`. Nothing has been run: the cloud has no data.

**What it tests.** Whether a stock falls, against the index, around the day its IPO lockup expires and pre-IPO holders may first sell. Supply growth is what predicted in crypto (`unlock_short` 149, `unlock_30` 152, the curve 167 to 175). The lockup is the same event for a stock, with a date fixed months ahead.

**The rule.**
- Events: `docs/lockup_short_events.csv`, one row per `xyz` single stock's lockup expiry, from its prospectus: the stated expiry date, or the IPO date plus the stated lockup (180 days when blank). Each row records the UTC date it was added. **The table ships empty**: the cloud could not check which recent IPOs trade on `xyz` or read their prospectuses, so the main agent fills it before the first run.
- Sessions: US cash sessions among the `xyz` daily bars (weekdays less `hl_xyz.US_HOLIDAY_MONDAYS`). The expiry session is the first session on or after the expiry date (`hl_events.session_of`).
- Position: short the stock from the close of the session before "5 sessions before the expiry" to the close of "5 sessions after it", so the 11 sessions from expiry - 5 to expiry + 5 are held. Size: 1 % daily risk on the stock leg (`broad.RISK_UNIT` over the stock's 30-day daily standard deviation through the entry close). Hedge: long `xyz:SP500` at the stock's 60-day beta known at entry (`hl_events.stock_beta`: rolling 60 days, the day before, clipped 0 to 3), held for the event.
- Costs: 10 bp a side on both legs, in and out. Funding: each leg's hourly `xyz` funding over the held hours (`hl_xyz._held_funding`; a short with positive funding receives).
- Each event's net return is one observation. No capital cap is needed, as the bar is on event returns.

**Rows fixed before prices (tightened from the draft).** "Event dates fixed in a file before any price is read" is enforced, not trusted: a forward event counts only if its row was added before its window's first session; the development rows are frozen at the first development reading that has any (their identities are hashed into `reports/lockup_short_dev_frozen.txt`) and a later run refuses them if they changed.

**The control.** For every event, the same window dates on a random `xyz` single stock (not an index, commodity, currency or fund named in the repo, not an event stock) with no event of its own within 20 sessions of the window, through the same sizing, beta hedge, funding and costs. A draw is the mean over the events; 200 draws (seed 8180).

**Development (added: the draft had none, and a forward reading must follow a development pass).** The events whose window closed on or before 2026-11-20. Bar: at least 3 events, mean net event return above zero, and above the control's mean.

**The holdout, locked: the forward events**, those whose window opens after 2026-11-20. Read once (`python -m apex.lockup_short run --open-holdout`), and only after development passed and 10 forward events have closed; before that the code prints the count and reads no return (`python -m apex.lockup_short count` reads dates only). Bar there, the draft's unchanged: at least 10 events, mean net event return above zero with t of 2 or more, above the control's mean plus 2 sd.

**Known weaknesses, stated before the run.** Few recent IPOs trade on `xyz`, so the forward count may take a year or more to reach 10, and the development step may never have its 3 events, in which case the forward reading never opens; that is the price of not reading a forward result without a development one. Lockups are often released early or in stages (earnings-linked releases), and the table holds one date a row. The daily bar's close is the UTC day's end, not the cash close. The single-stock list for the control excludes names by a fixed list, so an unlisted fund could be drawn.

**One cluster.** One trial. The main agent merges this, assigns the cluster number and raises the trial count by one.

Writes `reports/lockup_short_<time>.json`. Data on the PC: `data/hl/xyz` (daily bars and hourly funding of every `xyz` market, `universe.json`, as `hl_xyz.load` reads them; refreshed by the existing `hl_xyz` download), and the table `docs/lockup_short_events.csv`.

Trial count goes to 295.

## 126. `vol_band_matched`: cluster 249's volatility scaler at matched average risk, judged forward (cluster 297; registered 2026-11-20 before any run)

Draft: docs/pending/autopsy_new.md idea 9. Code: `apex/vol_band_matched.py`, tests `tests/test_vol_band_matched.py`. Nothing has been run: the cloud has no data. **This draft exists because of a 0.7-point miss**, and all of 249's dates were read.

**What it tests.** Whether scaling bayes_band by its own recent variance improves it when the scaled book carries the same average risk as the book it is compared with. 249 raised Sharpe in all three periods and halved the longest drawdown, and failed only on max drawdown (-20.3 % against -19.6 % on test), because its scaler's mean is above 1 (HL_EDGE autopsy, checked-and-not-changed note 4).

**The rule.** 249's scale, unchanged (`vol_band.scale_series`: s_t = clip(median over 365 days of the 20-day variance / the 20-day variance, 0.5, 1.5), from returns through t-1), divided by the mean of s over the 365 days ending t-1 (at least 60 values, as 249's median needs; the divisor is 1 before that). Applied as 249 applied its scale (`vol_band.apply_scale`): R_t = s_t r_t - |s_t - s_{t-1}| g_t x 4.5 bp, where r is the book's daily net return and g its mean gross exposure, so re-sizing is charged.

**The book.** For development, 249's own books (`vol_band.base_books`: bayes_band on `data/lab` test, fresh and y2026, Binance bars and funding, y2026's scaler history starting with build). For the verdict, bayes_band's paper book exactly as `estate_shadow.score_bayes_band` scores it: the 20 lab coins on Hyperliquid's own 1-hour candles (`data/live_estate`) and funding (`estate_shadow._hl_funding`), lengths 30/60/120, fixed slots (a missing coin is cash), 4.5 bp a side. It is rebuilt with `bayes_band_audit.components` because the stored paper record (`state/fund/estate/bayes_band_daily.parquet`) keeps the net only and the rule needs gross exposure; the rebuilt net is compared day by day with the stored record and the largest difference is reported. Days come in only once final by the paper record's own rule (`estate_shadow.final_from`).

**The control.** 249's, unchanged: the same scale series rolled round by a random 30 to n-30 days (same values, wrong dates), 100 draws, through the same `apply_scale` and re-sizing cost. As in 249 it is reported and is not in the pass. The bar's comparison is the unscaled book on the same days.

**Development (a precondition; added because a forward reading must follow a development step).** 249's six checks, unchanged, on 249's own dates with the matched scaler: Sharpe of R above r's on test, fresh and y2026; on test, max drawdown of R smaller in depth than r's, longest drawdown shorter, and the paired 30-day block bootstrap's p (share of 1,000 draws with Sharpe(R) - Sharpe(r) <= 0, seed 249) under 0.1. Those dates were all read, so **a pass there decides nothing; a fail there ends the study** and the forward reading never opens.

**The holdout, locked: the forward record**, from 2026-11-21 (the first whole day after registration). The scaler's history is the paper book's whole record before then (from its first Hyperliquid bar, about 2026-04-22), which is never scored. Read once, at 26 weeks of final days (`python -m apex.vol_band_matched run --open-holdout`), and only after development passed; before 26 weeks the code reports the weeks from bar and funding dates and reads no return. **The bar there:** 249's checks that apply to one period, each on the forward record: Sharpe of R above r's; max drawdown of R smaller in depth; longest drawdown shorter; bootstrap p under 0.1. *Why four and not six:* the forward record is one period, so 249's three per-period Sharpe checks are one check on it; the development step has already required all six.

**Known weaknesses, stated before the run.** 26 weeks of a trend book is few drawdowns, so the drawdown checks may be decided by one episode and the bootstrap has little power. The scaler's year of history is shorter than 365 days for the first months forward (the Hyperliquid record starts in April 2026), so early forward days use the mean of fewer days. The forward book is the Hyperliquid one, not the Binance one 249 measured.

**One cluster.** One trial. The main agent merges this, assigns the cluster number and raises the trial count by one.

Writes `reports/vol_band_matched_<time>.json`. Data on the PC: for development `data/lab/build`, `data/lab/test`, `data/lab/fresh2020`, `data/lab/y2026`, `data/funding_early`, `data/funding`; for the forward reading `data/live_estate/<coin>_1h.parquet` and `_funding.parquet`, `data/live_hl/<coin>_funding.parquet` (all kept fresh by `estate_shadow`'s hourly run), and the stored paper record `state/fund/estate/bayes_band_daily.parquet` for the check.

Trial count goes to 296.

## 127. `crowd_gate`: the shared positioning of large wallets as a gate on bayes_band's BTC and ETH legs (cluster 298; registered 2026-11-20 before any run)

Draft: docs/pending/autopsy_new.md idea 10. Code: `apex/crowd_gate.py`, tests `tests/test_crowd_gate.py`. Nothing has been run: the cloud has no data and no fills.

**What it tests.** Whether trend legs do better held only while large wallets as a group lean the same way. Cluster 39 found that the best, the worst and random large wallets were all right over seven months (2026-04-15 to 2026-11-04): the signal was their shared positioning, not skill. This uses that shared position as a gate on a trend book, not as a book to follow. Different from `copy_book` (284, mirrors vetted wallets) and `whale_exit` (281, exits when the best wallets leave a coin).

**The rule.**
- Wallets: cluster 39's eligible wallets (`hl_wallets.wallet_scores` on `data/hl/wallets.jsonl`: $25k of account value at T0 = 2026-04-15, 180 days of history and 20 PnL points before it; 373 in 39's run), frozen at the first download with each one's account value at T0.
- Fills: `hl_data.fills` from T0 into `data/hl/crowd_fills` (this study's own folder, so 39's registered later look on its own folder is not disturbed). A wallet whose fills since T0 overflow the venue's 10,000 is dropped, as 39 dropped them. Later downloads fetch only new fills and append; a wallet whose new fills overflow is marked stale from its last kept fill and counts zero after it. Coverage (listed, kept, dropped, stale) is reported every run.
- The crowd: per coin and hour, the mean over kept wallets of position value over account value at T0, each clipped at +/-3 (39's measure; positions rebuilt by `hl_wallets.positions`).
- The legs: bayes_band's BTC and ETH legs exactly as the paper record trades them (`estate_shadow.bayes_band_book` on Hyperliquid's 1-hour candles in `data/live_estate`, band_vt on complete 4-hour bars, lengths 30/60/120), 4.5 bp a side and Hyperliquid funding (`bayes_band_audit.components` and `net`), each of the six (coin, length) slots a sixth.
- The gate, **an hour late (tightened from the draft's "an hour late")**: a 4-hour bar stamped s decides at its close s + 4 h. It may use the crowd's position at the end of the hour stamped s + 2 h (that hour ends at s + 3 h, an hour before the close). The leg holds its weight only if that net position has the same sign; otherwise it is flat for the next bar. A crowd of exactly zero, or no reading, shares no side.

**The control.** The same share of the legs' held time shut, at random: for each slot, the gate's shut bars counted among the bars the leg holds, and the same number in spells of the same lengths placed at random among those held bars (`hl_more.random_spells` on the held bars only), so the control removes as much time in the market as the gate; 100 draws (seed 39284). *Tightened from the draft's "the same share of days gated at random spells": counted in held 4-hour bars, the unit the gate acts on.*

**The bar** (the draft's, unchanged), all of: daily Sharpe of the gated legs above the ungated legs' on the same days; maximum drawdown no larger; Sharpe above the control's 95th percentile.

**Development (added: a forward reading must follow a development step).** 2026-05-15 to 2026-11-20: the fills start at T0 (2026-04-15) and the Hyperliquid candles about 2026-04-22, so the legs get three weeks of bars first. The bar above, read once a download covers 2026-11-20 (the run refuses until the fills and bars are final through that day). These dates were read by cluster 39 for the wallets and by the paper record for the legs, so a development pass is weak and decides nothing by itself.

**The holdout, locked: the forward record**, from 2026-11-21, read once at 12 weeks of final days (`python -m apex.crowd_gate run --open-holdout`), only after development passed; before 12 weeks the code reports the weeks from bar, funding and fill dates and reads no return. A day is final once bars and funding are (`estate_shadow.final_from`, the paper record's rule) and the fills have been downloaded past it. The bar there is the same.

**Known weaknesses, stated before the run.** The crowd is cluster 39's 2026 list, so wallets that stopped trading still count with their last position and new large wallets never join. Fills overflow over time, so the crowd thins; coverage is reported. Two coins and twelve weeks give a small sample: one market move can decide it. The list is who the leaderboard showed in 2026, with the survivor bias 39 named.

**One cluster.** One trial. The main agent merges this, assigns the cluster number and raises the trial count by one.

Writes `data/hl/crowd_fills/` (fills, the frozen list, meta.json) and `reports/crowd_gate_<time>.json`. Data on the PC: `data/hl/wallets.jsonl` (cluster 39's wallet list), network access to the venue's info endpoint for `download`, `data/live_estate/BTC_1h.parquet` and `ETH_1h.parquet` (and their `_funding.parquet`), `data/live_hl/BTC_funding.parquet` and `ETH_funding.parquet`.

Trial count goes to 297.

### Result for section 111 (`cap_switch`, cluster 282), development, 2026-11-20 13:55 UTC (reports/research/cap_switch_20261120T135544Z.log)

FAILS. 76 interval cuts in development (65 from 8 h to 4 h, 9 from 4 h to 1 h, 2 from 8 h to 1 h). Shorting the crowded side for 3 days:
mean +3.1 %, t 1.13 against the bar of 2; the control +0.26 %. The 4 h to 1 h cuts (9 events) averaged +10 % but are too few to stand alone,
and splitting them out after the fact would be a new trial. Holdout not opened. No paper book.

## 128. `event_blacklist`, failed event shorts as a risk filter on `carry_cap` (cluster 299, registered 2026-11-20 before any run)

Written 2026-11-20, before any run of this rule. Drafted as idea 1 of docs/pending/autopsy_new.md; the owner said build it. Code: `apex/event_blacklist.py`,
tests `tests/test_event_blacklist.py` (synthetic data only). Nothing here has been run on real data.

## What it tests

Whether the days that three failed event shorts picked out are days on which a **long** in that coin loses, so that taking those longs out of the working carry
book improves it. `warned_short` (204) and `leverage_cut` (207) failed only because a hedged short on any thin coin also earned on those days (controls 0.51 and
0.63), and `upbit_listing` (197) survived on Binance's list (the median coin lagged BTC by 6 to 11 % over 14 days) but had too few events on this venue. None of
them asked the narrower question. This trades no event: it removes positions.

Not ruled out by earlier registrations: 204 and 207 ruled out "the opposite" (a long on the event) and 207 "raises as a long"; this is neither. It is not another
floor, hold or cut size of the shorts either, as no short is taken.

## The rule

- **The book:** `carry_cap` exactly, as `apex.hl_plus.capped_book(hl_weights(sig, D, top=100), D)` builds it (cluster 141, and the base of 142 to 144): seven
  weekdays, this venue's 100 largest, `-binance_funding` summed over 7 days, inverse volatility, sized by the book's own trailing volatility (`hl_hold.vol_scale`),
  then no coin past 5 % of capital, this venue's taker, slippage and funding (`hl_angles.hl_net`). Panel: `hl_search3.extended_panel(HL_HOLD[1])`.
- **The events**, each dated by the UTC day it became public and so known at that day's close, read onto this venue's names by `hl_flow.to_venue`
  (Binance's 1000PEPE is kPEPE here):
  1. a Binance monitoring tag or spot delisting notice on the coin (`hl_notice.notice_sides`, 204's titles, `data/notices/notices.parquet`);
  2. a Binance notice lowering the perp's maximum leverage (`hl_notice.cut_sides`, 207's, `data/notices/leverage.parquet`); a raise is no event;
  3. the coin's first day on Upbit's won market (`hl_wide.listing_sides`, 197's; a market there when Upbit's record starts is no event).
  No liquidity floor and no minimum age are applied to the events (`age=0`, every coin eligible): those were the shorts' trading rules, and the carry book's own
  list decides what is held.
- **The filter:** after an event on day d, the coin's position at the closes d to d+13 (14 days, the shorts' hold) is set to zero **if it is long**. Shorts are
  untouched. The zeroing is applied after the vol scale and the 5 % cap (`capped_book`'s `keep` mask, added 2026-11-20 with no change to its default), so the weight
  removed is given to no other coin, and the vol scale is carry_cap's own.
- **A day late:** signal and events both read one day later (`hl_weights(..., delay=1)`, suspension shifted a day). **Double cost:** `hl_net`'s costs times 2.

## The control

For each suspension that bites (a run of suspended days on one coin is one leg, however many events made it, so two notices a day apart count once; it bites if the
coin is long at some close inside it), a coin drawn at random among the book's longs at that leg's first long close, not itself suspended by an event and not already
drawn there, has its long legs set to zero from that close to the real leg's end. Same number of legs, same days, same book, same scale. **30 draws**, seed 20261120.

## The bar, on development (`HL_DEV`, 2023-06-13 to 2025-06-30)

All of:
- Sharpe above carry_cap's, both as recorded (1.52) and as computed on the same panel in the same run, whichever is higher;
- annual return (compounded) not lower than carry_cap's on the same dates;
- Sharpe a day late above zero, and at double cost above zero;
- Sharpe above the control's mean plus 2 sd;
- at least 20 suspended long legs on development (tightened from the draft, as 204 and 207 each needed 20 events). Fewer and it fails as under-powered.

## The holdout

`HL_HOLD`, 2025-07-01 to 2026-09-30, opened **once** by `python -m apex.event_blacklist run --open-holdout`, which refuses unless development passed and records the
opening in `reports/event_blacklist_holdout_opened.txt` before reading it. It survives on the same checks as development, with carry_cap's recorded holdout Sharpe
1.96 (or the computed one, if higher), at least 20 legs, and the control on the holdout dates. **carry_cap has been seen on these dates** (and the volume seam fix of
2026-11-20 can move carry_cap's own holdout figure a little), so a pass is weak: it earns a forward paper run beside carry_cap from the day it passes, and changes no
running book.

## Weak points known now

- Monitoring tags begin in October 2023 and leverage cuts rose sharply in 2025, so development holds fewer events than the holdout.
- The events are Binance's and Upbit's, read onto this venue by name: a coin listed here but never on Binance has no event, and a same-ticker different token would be
  mis-mapped.
- A filter that removes longs makes the book net short on those days; the control removes the same number of longs, so a pass must beat that, not just the drift.

## One cluster

One cluster, one trial. Trial count 292 at this writing; it goes to 293 (or the next free number) when merged.

## Data on the PC

`data/hl/d1/*.parquet`, `data/hl/funding_recent/*.parquet` and `data/hl/stats/{daily_usd_volume_by_coin,funding_rate,hlp_positions}.parquet` (what `extended_panel` reads),
`data/universe/*.parquet` (Binance funding by `binance_funding`, and `load_universe` for Upbit's listing ages), `data/notices/notices.parquet`,
`data/notices/leverage.parquet`, `data/wide/upbit/*.parquet` (`hl_wide.upbit_panel`, from `python -m apex.data.wide`).

Trial count goes to 298.

## 129. `peak_skip`, exit_learn's failed `exit_peak` model as an entry filter (cluster 300, registered 2026-11-20 before any run)

Written 2026-11-20, before any run of this rule. Drafted as idea 2 of docs/pending/autopsy_new.md; the owner said build it. Code: `apex/peak_skip.py`, tests
`tests/test_peak_skip.py` (synthetic data only). `apex/exit_learn.py` gained `walk_models`, `feature_matrix` and `candidates`, factored out of `meta_cut` so
this reads the same fitted models; `meta_cut`'s cuts are bit-identical to before (checked on synthetic panels, all three sleeves, both model kinds).

## What it tests

Whether the top that `exit_peak` sees (cluster 280: out-of-sample AUC 0.61 to 0.62) is worth acting on where acting costs nothing. 280 failed because closing a leg
at the top and coming back at the next rebalance cost more than the give-back avoided. Here nothing held is ever closed: at a rebalance, a leg the sleeve would newly
open is not opened when the model says the top is about here.

## The rule

- **Books:** the same as 277 to 280: `apex.broad.sleeves`' `xs_carry` and `xs_mom` (weekly, Mondays) and `ts_trend` (daily) on the Binance perp universe
  (`leg_exits.load`, which is `cross_venue.panel("binance")`), broad's costs (5 bp taker plus rank slippage) and funding, via `leg_exits._net`.
- **The model:** `exit_learn`'s `exit_peak`, untouched: features `exit_learn.episode_features` (FEATURES, each known at that day's close), label "at most 0.5 sigma
  more gain in this episode's next 30 days", HistGradientBoosting (200 rounds, rate 0.05, 15 leaves, 100 rows a leaf, L2 1.0, random_state 0), refitted every
  1 January and 1 July that has two years of data behind it, on every labelled row before the refit less a 30-day embargo (`exit_learn.walk_models(..., "peak")`).
- **An entry:** the first held day of an episode in the sleeve's own weights (`days == 1` in `episode_features`), with every feature known.
- **The skip:** an entry inside a model's period is skipped when that model's probability on it is at or above the **90th percentile of the probabilities the same
  model gives the entries of its own training window** (every entry dated before the refit less the 30-day embargo). Tightened from the draft's "top decile of its own
  training window": the model is taught on legs already 1 sigma or more in profit, so its probability at a fresh entry is an extrapolation, and on synthetic data the
  decile of the rows it was taught on was never reached by `xs_carry`'s entries (zero skips). Entries are therefore compared with entries. Written before any real run.
- **A skipped leg** is flat until the sleeve's next rebalance that still holds it (the next Monday for the weekly sleeves, a change of sign for trend), and its
  weight goes to no other leg: `exit_learn._apply_cut`, the handling 277 to 280 gave a closed leg. Nothing held is closed.

## The control

The same number of skips in the scored period, drawn at random among the entries a model judged in that period, through the same `_apply_cut`. **20 draws**, seed
20261121.

## The bar, on development (2022-06-01 to 2024-12-31)

277's, in **every** sleeve: the daily difference against the sleeve held as it is has a mean above zero with t of **2.0** or more; the rule's Sharpe is at least the
random-skip mean plus two of its sd; and at double cost the difference's mean is still above zero. The draft's bar is kept as stated. (Clusters 279 and 280 raised t to
2.7 and 3.0 because they searched 8 and 12 exits jointly; this is one entry rule, one trial. The main agent may raise it; it is never lowered.)

## The holdout

2025-01-01 to 2026-09-30, never opened for 277 to 280. Opened **once** by `python -m apex.peak_skip run --open-holdout`, refused unless all three sleeves passed
development; the opening is recorded in `reports/peak_skip_holdout_opened.txt`. It survives on the same bar in every sleeve on the holdout dates. A pass changes no
stack: it becomes a registration for the stacks' own entries and the owner's decision.

## Weak points known now

- A model exists only from the first refit with two years of data behind it, so on development the filter acts only after that (the report lists each period's first
  day, threshold, entries and skips).
- A skip costs a weekly sleeve one week and a trend leg its whole sign episode, so the trend sleeve is affected far more per skip.
- The model was found to see tops on these dates (280's development), so development is not new to the model, only to this use of it.

## One cluster

One cluster, one trial. Trial count 292 at this writing; it goes up by one when merged.

## Data on the PC

`data/universe/*.parquet` (close, qvol, funding per Binance perp; what `cross_venue.panel("binance")` reads). scikit-learn and numba, already used by
`exit_learn` and `leg_exits`.

Trial count goes to 299.

## 130. `xyz_mom`, the inverse of `xyz_reversal` on its never-opened holdout (cluster 301, registered 2026-11-20 before any run)

Written 2026-11-20, before any run of this rule. Drafted as idea 4 of docs/pending/autopsy_new.md; the owner said build it. Code: `apex/xyz_mom.py`, tests
`tests/test_xyz_mom.py` (synthetic data only).

## What it tests

Whether five-day momentum, rather than reversal, holds among `xyz` single stocks. Cluster 111 (`xyz_reversal`) lost Sharpe -2.24 on development against a
random-signal control of -1.28, about one control spread worse than chance, and its registration did not rule out the opposite.

## The rule

`hl_angles.rev_weights` with its signal's sign reversed through its own `sig` argument: long the best five-day log return and short the worst (top and bottom
third, `hl_edge.balanced`), among the 30 largest `xyz` single stocks by trailing 30-day median volume (known the day before), inverse 30-day volatility, a seventh
rebalanced each weekday. Costed and sized by `hl_angles.rev_book`: 10 bp a side, funding charged on what is held, vol-targeted to 10 %. Stocks are
`hl_angles.stock_columns` of the `xyz` panel from `hl_xyz.load` (finished bars only). A day late: `rev_weights(..., delay=1)`. Double cost: 20 bp a side.

## What development is here

111's development dates (2025-10-13 to 2026-05-31) were read for the opposite sign, so **they decide nothing about this rule**. What runs on them is a build check
and nothing else: gross of cost, this book's daily return must be the negative of 111's (to 1e-9 on at least 99 % of days; ties in rank can differ). It compares
returns, never Sharpes, so no performance is read into the decision to open the holdout. `python -m apex.xyz_mom run` runs it.

## The control

111's: a random standard-normal signal through the same `rev_weights` and `rev_book`, **100 draws**, seed 20261123, scored on the holdout dates.

## The bar, on the holdout (111's never-opened holdout, 2026-06-01 to 2026-09-30)

All of: Sharpe above 0.75, a day late above zero, at double cost above zero, and above the control's mean plus 2 sd. Opened **once** by
`python -m apex.xyz_mom run --open-holdout`, refused unless the build check passed, and recorded in `reports/xyz_mom_holdout_opened.txt` before it is read (a second
opening is marked as no new evidence in its report). After that it is judged forward, on paper, from 2026-10-01; that forward scorer is not built here.

## Caution, written now

`xyz_crowd` (66), the opposite of 64, swapped sign between periods (2.68 on development, -2.65 on holdout). Four months are a short holdout, and a pass on them is
weak: it earns a forward paper run, nothing more. The `xyz` record also misses its delisted markets (HL_EDGE section 11, "Survivorship"); on a momentum book those
are likely losers that were bought, so the bias runs in the rule's favour.

## One cluster

One cluster, one trial. Trial count 292 at this writing; it goes up by one when merged.

## Data on the PC

`data/hl/xyz/universe.json` and `data/hl/xyz/d1/*.parquet`, `data/hl/xyz/h4/*.parquet`, `data/hl/xyz/funding/*.parquet` (what `hl_xyz.load` reads; the 4-hour
bars are loaded but not used by this rule).

Trial count goes to 300.

## 131. `holiday_fade`, the weekend fade moved to Asian exchange holidays, judged forward (cluster 302, registered 2026-11-20 before any run)

Written 2026-11-20, before any price of a counted closure exists (the first counted closure's last home session is 2027-02-05). Drafted as idea 5 of
docs/pending/autopsy_new.md; the owner said build it. Code: `apex/holiday_fade.py`, tests `tests/test_holiday_fade.py` (synthetic data only).
`hl_xyz.weekend_fade`'s per-weekend arithmetic was factored out into `hl_xyz.fade_event`, which `weekend_fade` now calls; its output is bit-identical to before
(checked on synthetic worlds in every mode: stale signal, double cost, standard fee, sign, holidays skipped, delist exit, random side).

## What it tests

Whether `weekend_fade`'s mechanism (a thin book sets the oracle while the home market is shut, and the price snaps back when it reopens) shows in the longest
closures there are. `night_fade` (68) failed its holdout, and the registry's reason was that weekends have longer closures and thinner books than weeknights. Asian
exchange holidays (Lunar New Year, Chuseok, Golden Week, China's Labour Day and National Day) shut a home market for two to five sessions plus weekends. Section
11 also said no further closed-session fade would run on dates already seen, so this one counts only closures after its registration.

## The rule

- **Markets:** the `NIGHT_LOCAL` single stocks on `xyz`, each with its home exchange as `night_fade` grouped them: KRX (SKHX, SMSN, HYUNDAI), HKEX (MINIMAX,
  ZHIPU, SHEIN), mainland China (GIGADEV, CXMT, UNITREE, CAMBRICON, CATL, AMEC, INNOLIGHT, YMTC), JPX (KIOXIA, SOFTBANK, IBIDEN). India's RELIANCE and JIO are
  left out, as the draft names only Korean, Japanese and Chinese holidays.
- **Closures:** from the table fixed in code (`HOLIDAYS`, below), a run of shut weekdays, weekends inside it bridged, of **two or more sessions**. Its last home
  session is the weekday before it, its reopen the weekday after. **A Monday reopen is left out**: that window is `weekend_fade`'s own for these markets, so no
  position is counted twice (as `night_fade` left Sunday nights to it). Only closures whose last home session is after 2026-11-20 count.
- **The arithmetic** is `weekend_fade`'s (`hl_xyz.fade_event`): against the move from the last home close to four hours before the reopen when it is 1 % or more,
  in four hours before the reopen and out four hours after, one times capital per closure split by inverse 30-day volatility, the entry side at twice the slippage
  (`slip_bp` by volume rank, growth-mode fees), funding charged, the $1M trailing median volume floor and volatility as known on the last home session.
  On the 4-hour bars: the last home close is `night_fade`'s reference, the bar closing at 12:00 UTC on the last session (16:00 UTC for Japan, whose night session ends
  at 15:00); every exchange here reopens between 23:20 and 01:30 UTC (`night_fade`'s table), so to the nearest bar the window is `weekend_fade`'s: **in at 20:00 UTC
  the evening before the reopen day, out at 04:00 UTC on it**.
- **Late:** the move read a bar earlier (to 16:00 UTC), entering at the same time, as `weekend_fade`'s stale version. **Double cost** and the **standard 9 bp fee**
  are reported; double cost gates.
- **Prices:** the venue's own finished 4-hour bars as `hl_xyz.load` reads them, forward from registration. The draft says "on the tape's real prices"; that is read
  here as forward, recorded prices with nothing backfilled from before registration. The tape's book snapshots are not used for the return, and a real-cost reading
  from them (as `hl_xyz.report_costs` does for weekends) is not built.

## The holiday table (fixed 2026-11-20, before any price of these closures was read)

Sources, read 2026-11-20: KRX, the 2027 calendar guidelines (Korea Aerospace Administration) plus KRX's year-end closing on 31 December; JPX, jpx.co.jp
"Market Holidays" for 2026 and 2027 plus JPX's standing closure of 1 to 3 January; HKEX, circular SEHK CT 077 of 2026-06-01 (2027 holiday arrangements);
mainland China, the State Council's 2027 schedule (Guo Ban Fa Ming Dian [2026] No. 10, 2026-11-05), the exchanges trading no weekend make-up day. KRX's closure
on 2027-05-03 (Labor Day's substitute) is not confirmed for the exchange; it is a single Monday, so it changes no closure. Table hash (first 12 hex of
`table_hash()`): `61a313bbd97e`.

Counted closures in the table (exchange, last session, reopen, sessions):

| Exchange | Last home session | Reopen | Sessions |
|---|---|---|---|
| HKEX | 2027-02-05 | 2027-02-10 (Wed) | 2 |
| KRX | 2027-02-05 | 2027-02-10 (Wed) | 2 |
| HKEX | 2027-03-25 | 2027-03-30 (Tue) | 2 |
| China | 2027-04-30 | 2027-05-06 (Thu) | 3 |
| JPX | 2027-04-30 | 2027-05-06 (Thu) | 3 |
| KRX | 2027-09-13 | 2027-09-17 (Fri) | 3 |
| China | 2027-09-30 | 2027-10-08 (Fri) | 5 |
| JPX | 2027-12-30 | 2028-01-04 (Tue) | 2 |

Left out by the Monday rule: China's Spring Festival (reopens 2027-02-15) and the New Year closures of KRX and JPX (reopen 2027-01-04). The table ends 2028-01-04.
**It must be extended for 2028 from the published calendars before 2028 begins**, adding the new table's hash to `TABLE_VERSIONS` with its date in this
registration; a closure added after its last home session has closed does not count. The verdict is refused while the table's hash is not a registered one.

## The control

A random side per leg through the same arithmetic (`fade_event`'s `rng`), **200 draws**, seed 20261124; its mean per reopen day over the draws.

## The bar (112's, on the forward closures)

Closures that share a reopen day (Lunar New Year in Seoul and Hong Kong, Golden Week in China and Japan) are one observation, their mean, so t is not overstated
(tightened). All of: at least **15 counted closures that traded**; mean return per reopen day above zero with t of 1.5 or more; the late version's mean above zero;
the double-cost mean above zero; the random side's mean at or below zero.

## The holdout

There is no development period: every closure is forward. `python -m apex.holiday_fade run` lists the counted closures that traded and their legs, and no return.
`python -m apex.holiday_fade run --open-holdout` gives the verdict **once**, refused until 15 closures exist and the table is a registered one, and records the
opening in `reports/holiday_fade_holdout_opened.txt`. At about eight closures a year on this table, that is around the fourth quarter of 2028.

## Weak points known now

- Few markets, often related, and many may fail the $1M floor; a closure with no leg does not count, so the wait may be longer.
- Two closures a year share a reopen day, so independent observations are fewer than closures.
- The venue's handling of Asian holidays (whether the oracle follows the book for the whole closure) is the deployer's and was not checked against these dates.

## One cluster

One cluster, one trial. Trial count 292 at this writing; it goes up by one when merged.

## Data on the PC

`data/hl/xyz/universe.json`, `data/hl/xyz/d1/*.parquet`, `data/hl/xyz/h4/*.parquet` and `data/hl/xyz/funding/*.parquet` for the `NIGHT_LOCAL` markets (what
`hl_xyz.load` reads), kept current by the hourly tick's builder-bar refresh that `weekend_fade`'s forward record already uses.

Trial count goes to 301.

### `absorb_gate` (autopsy idea 3) is built but NOT registered (2026-11-21)

Cluster 209's registration said that if `absorb_low` failed, the opposite would not be tried and the share would not be used to size another
book. Gating trend's shorts on a high share is close to that second use, so the commitment stands: apex/absorb_gate.py stays in the tree,
unrun and uncounted. Reopening it is the owner's call, as a new registration that says why 209's line no longer applies.

### Results, 2026-11-21 00:50 UTC, development only (holdouts stay locked)

- `meme_perps` (117): FAILS. Sharpe -0.35, -3.8 % a year, drawdown 10.3 %; random-sign control mean -0.17. By family: carry -1.55, trend 0.21, weekend -0.80.
- `vol_premium` (118, a proxy): FAILS the bar despite Sharpe 1.13 and +14.6 % a year with the control (priced at realised vol) at -0.67, book
  less control t 3.81: the drawdown is 22.3 % and the Monte Carlo 95th percentile drawdown 50 %; 12 of 110 weeks lost over 5 %. As registered,
  a pass would only have justified Deribit data and an account.
- `hour_season` (241) rerun after the 4 h / 1 h funding fix, development only: still no passing book; BTC 21-22 UTC and ETH 21-22 UTC drift
  of 3 to 8 bp, under a round trip, as before.
- `cap_study` (119): the stack_core mainnet book replayed 2024-02 to 2025-11 loses at every cap (no cap -6.1 % a year, Sharpe -0.29, drawdown
  22.3 %; 5 % cap -12.6 %), and the 10 % exchange stops fired 2,825 times. This contradicts the carry record and is under investigation as a
  possible replay error before it is read as evidence (2026-11-21). No cap is chosen; the holdout stays locked.

### `cap_study` (119): the loss is real, not a replay error (2026-11-21)

A separate read-only rerun on the PC through cap_study's own functions reproduced the log exactly (review/CAP_STUDY_INVESTIGATION.md in the
cloud workspace). Funding sign, units, interval, day alignment, costs, universe floor and the stop logic all check out. Development
2024-02-01..2025-11-10, by part: carry 1x with weights held between rebalances -0.3 % a year (Sharpe 0.02); carry 3x with the throttle
-6.5 % (Sharpe -0.34, drawdown 21.5 %); bayes_band alone at 0.25 -0.5 %; the full book -6.1 %.

**Restatement of the carry evidence for the live signal lag.** The registered carry record (sections 1.25 / 1.34) trades on the same day's
Binance funding signal. Live, `hl_shadow.refresh_carry` sees that signal a day late and trades it on Monday. The "one day late" check
(Sharpe 1.62) delayed the trade with Monday's full signal (`delay=1`); it never tested the live form, a Monday trade on a signal that
ends on Sunday. The live form's development Sharpe is 0.01 in cap_study and 0.08 in the research module (the gap is the volume floor), and
0.69 over 2024-01..2026-09, almost all of it from 2026. **Section 109's carry leg therefore has no development evidence in its live form.**
At 3x with the 10 % drawdown stop the pilot would have been flattened by 2024-03-31.

By rebalance weekday the live form's development Sharpe was Mon 0.01, Tue 1.42, Wed 1.24, Thu 1.14, Fri 0.84, Sat 0.26, Sun 0.14, and all
seven days staggered 0.80. That comparison was chosen after looking and is not evidence; it is registered as its own test before any run.

Consequences: no cap is chosen and the mainnet pilot is not armed. The testnet keeps running unchanged as a forward record (no real money),
but its 5x carry is read as untested, not as a confirmed edge. cap_study's holdout stays locked.

### Results, 2026-11-21 01:08-01:14 UTC (PC research queue)

- `rebalance_clock`: FAILS development (2020-23 saving -1.93 bp a dollar, t 0.29, random-hour mean -1.90). 2026 stays locked.
- `statarb_band` (idea 7): passed development (Sharpe 0.82, 0.36 at double cost, random-side mean -0.41), so the holdout was opened once
  as registered: **FAILS its holdout** (2025-01..2026-09 Sharpe -2.33, -1.86 before costs; the glide without the band -2.40). Note to check:
  the holdout's random-side controls read mean 0.00 and best 0.00, which looks like the control did not run on that window; the verdict
  does not depend on it (the book itself is deeply negative).
- `lockup_short` count: 0 events in development and forward; nothing to judge.
- `event_blacklist` (128): FAILS. Sharpe 1.583 against the 14-day-pause control's mean 1.580 (sd 0.059): the pause changes nothing.
- `peak_skip` (129): FAILS (xs_carry t 0.84 and the other sleeves below the bar).
- `xyz_mom` (130): build check passed, holdout opened once: **FAILS** (2026-06..09 Sharpe -3.20, control mean -1.51). Both signs of the
  xyz five-day rule lose: there is no five-day effect to trade there.
- `holiday_fade` (131): 0 closures since registration; collecting until late 2028 as registered.
- `stress_committee` (no trial): first real run written to reports/stress_committee_20261121T011026Z.md.
- `outcome_basis`: COLLECTING (19 development positions settled).
- `funding_exits` (287) and `cross_venue` (270): cannot run; the Bybit and OKX downloads fail on the PC's DNS (getaddrinfo failed), so
  data/venues/bybit and okx are empty.
- `idea_mill`: the propagation lens failed with HTTP 402 (the idea model's account is out of credit); the base run queued 11 ideas.

## 132. `carry_timing`, the live carry book rebalanced as seven 1/7 tranches, one each weekday, instead of all on Monday (cluster 303, registered 2026-11-21 before any run)

Written 2026-11-21, before any run of this rule on real data. The cloud has no data, so nothing here has been run on it. Code: `apex/carry_timing.py`
(`python -m apex.carry_timing run [--open-holdout]`), tests `tests/test_carry_timing.py` (synthetic data only). `apex/cap_study.py` gained optional
`days` and `w` arguments on `carry_book` and `prepare`. Their defaults are the Monday book, so cap_study's own runs are unchanged (tested).

## What it tests

Whether the carry leg as it trades live does better when it is rebalanced a seventh at a time on every weekday rather than all at once on Monday.
The signal, its lag, the universe, the sizing, the costs and the limits stay the same.

Why now: cap_study (HL_EDGE 119, "the loss is real") found the live form had a development Sharpe of about 0.01 on 2024-02-01..2025-11-10. The live
form is Binance funding over 7 days, known a day late (`hl_shadow.refresh_carry`: `known = B.rolling(7, min_periods=5).sum().shift(1)`), traded on
Monday, so the signal ends on Sunday. A later look by rebalance weekday gave Mon 0.01, Tue 1.42, Wed 1.24, Thu 1.14, Fri 0.84, Sat 0.26, Sun 0.14, and
0.80 for all seven staggered. **That look was chosen after seeing the data and is not evidence.** This registration tests only all seven at a seventh
each. Tuesday, or any other single best day, is **not** tested: picking it would be the choice made after looking. If this fails, no single weekday is
tried on these dates afterwards.

## The rule

Both books are cap_study's `stack_core` carry leg, replayed one decision a day through `cap_study.prepare` and `cap_study.simulate`. Only the
rebalance weekdays differ.

- **Signal.** `cap_study.carry_signal`: minus the sum of Binance daily funding over days t-7..t-1 for the decision at day t's close. It is exactly
  live's one-day lag, not zero days and not two (tested).
- **Weights.** `hl_shadow.carry_weights`: top and bottom third of the 50 largest at the live 5e5 floor, inverse 30-day vol, the forward delisting rule.
  - Monday (the live form): `days=(0,)`.
  - **Seven tranches (the rule): `days=(0, 1, 2, 3, 4, 5, 6)`.** Each tranche is the full target computed at its own weekday's close, held until that
    weekday comes round again, at a seventh of the book. On any day only that day's tranche is refreshed.
- **Sizing.** `hl_shadow.sleeve_scale` (10 % vol on the sleeve's own causal 90-day record, as live). Each book is scaled on its own record by the same
  rule. Then core_targets' 0.5 and stack_targets' 2, times `MAINNET_CORE_CARRY_MULT` 3 and `dynamic.throttle`'s rule, max(0, 1 - drawdown / 25 %), on
  the book's own simulated equity.
- **Limits.** `desk/risk.review` with the pilot's limits: 2x gross, 4x turnover, a **5 % coin cap**. That was `mainnet.MAX_COIN` on 2026-11-21, and it
  is fixed here, so a later change of the live cap does not move the test. A cycle over the turnover limit is held.
- **What is left out.** No bayes_band, hedge or weekend fade: this is the carry leg alone, so the throttle reads the carry leg's equity.
- **Accounting and costs.** A weight decided at day t's close earns t+1's close-to-close return less t+1's Hyperliquid funding. Each day's trade from
  the drifted weights to the targets is charged per coin: taker 4.5 bp plus 2 bp (ten largest) or 6 bp. Only the day's own tranche changes its target,
  so each tranche's refresh is charged in full on its own day (tested). A coin whose price stops is closed at its last price plus 6 bp.

## The control

The same book, rebalanced in full once a week on a weekday drawn at random for each week. It has Monday's turnover profile, at random weekdays.
**20 draws, seed 20261121.** Each week's day is drawn from (seed, draw, that week's Monday) alone, never from data, so the dates loaded cannot steer it
(tested). Reported beside it: the share of draws that Monday beats.

## What development is here

2024-02-01..2025-11-10 was looked at for exactly this question, so **it decides nothing**. `python -m apex.carry_timing run` prints it labelled
NOT EVIDENCE.

Its one use is a build check. The Monday sleeve at 1x, before vol targeting (`cap_study.sleeve_net`), must reproduce the investigation's development
Sharpe of 0.01 within 0.03. That shows the data and the code path are the ones the investigation read. If it does not, `--open-holdout` refuses and
records nothing. The seven-tranche sleeve's 0.80 and the single-weekday table are printed beside the investigation's figures, for comparison only.

## The holdout, and which dates are clean

**No historical date is clean for this question.**

- **Development (2024-02-01..2025-11-10)** has been looked at for this question.
- **cap_study's holdout (2025-11-11..2026-09-30, 324 days)** has never been opened through cap_study. These dates were seen for this carry signal:
  - cluster 42's holdout (`binance_carry` from 2025-07);
  - clusters 43 and 45 (2026-04-04..2026-09-30). Cluster 45 included the live form, rebuilt and one day late, on Mondays: Sharpe 2.16;
  - cluster 98's weekday table and seven-weekday stagger on 2025-01..2026-09, with the same-day signal (Monday 1.15, all seven 1.57);
  - the investigation's whole-record figure for the live Monday form (0.69 over 2024-01..2026-09, vol-targeted 1.95 in 2026).

  What has not been computed on these dates is the comparison registered here: the seven-tranche live form against the Monday live form. Its
  ingredients are partly known, so a holdout pass is **weak evidence**.

The test therefore has two parts.

1. **The holdout, opened once.** `python -m apex.carry_timing run --open-holdout`:
   - It refuses unless the build check passed.
   - It refuses a second opening, and a refusal reads nothing of the holdout.
   - It writes `carry_timing <time>` to `reports/carry_timing_holdout_opened.txt` before the holdout is read.
   - The replay runs from 2024-02-01 so that the throttle and the vol scale have their whole path. It is scored on the holdout dates only, with
     drawdown measured from their own start.
   - The result goes to `reports/carry_timing.json` and is also kept in `reports/carry_timing_holdout.json`, which a later development run does not
     overwrite.

   Opening it uses cap_study's holdout dates for the carry leg. If cap_study is later rerun on a seven-tranche carry (the investigation's step 3),
   those dates are not clean for it, and its registration must say so.
2. **A forward paper record, the only clean test.** It starts on the first UTC day after the main agent switches it on, and that day is written in
   its first record. Earlier days are not counted, even though hl_shadow's re-simulation from cached prices could fill them.
   - **Books:** two 1x sleeves on `hl_shadow.refresh_carry`'s live inputs, scored by `hl_shadow.carry_score` (net of cost and funding): the
     seven-tranche `carry_weights(..., days=tuple(range(7)))` and the Monday `carry_weights(...)`.
   - **Related, but not this record:** hl_shadow's `pm_core_7` has carried the seven-weekday live-form carry since 2026-11-07, blended half and half
     with the HYPE sleeve.
   - **When it is read:** at 26 weeks it is read and decides nothing. At 52 weeks it decides.
   - **Decision bar:** the seven-tranche sleeve passes `hl_shadow.verdict_carry` (52+ weeks, weekly t >= 2, mean above zero, the bar of
     binance_carry's own forward record in HL_EDGE 5), and its Sharpe is above the Monday sleeve's over the same days.
   - **Not built here.** docs/pending/carry_timing_wiring.md gives the exact calls.

## The bar, on the holdout (fixed now)

The holdout passes only if all five conditions hold, on the primary books above:

1. the seven-tranche book's Sharpe (365) is above **0.5**, the repo's holdout survival bar (`hl_xyz.HOLD_SHARPE`);
2. its Sharpe is above the **Monday live form's** on the same dates;
3. its Sharpe is at or above the **random-weekday control's mean**;
4. its Sharpe is above **zero at double cost**;
5. its **max drawdown is within 10 %**, the pilot's own stop (`mainnet.DEFAULTS["max_dd"]`).

Reported, and not part of the pass:
- the paired daily difference, seven less Monday (bp a day, t, correlation);
- turnover and days held by the turnover limit;
- the 1x raw sleeves.

**Deflated Sharpe.** It is computed at `apex/trials.py`'s `REGISTRY_TRIALS` read at run time (302 once this is merged) with `hl_edge.FIRM_VAR_SR`,
and it is recorded with the trial count it used. The firm's gate is DSR above 0.90 (`PORTFOLIO_GATES`). On 324 days at 302 trials, that gate needs
a Sharpe of about **4.0** with normal returns: the expected maximum of 302 trials alone is 2.64. It is stated now that the gate is not expected to be
met. That is why the holdout can earn only paper, whatever it shows.

## What a pass would and would not justify

- **A holdout pass** justifies the forward paper record above, beside the Monday one, and nothing else.
- **A forward pass at 52 weeks** justifies a written proposal to the owner. It does not justify a change. Moving the live carry from Monday to seven
  tranches would touch:
  - `hl_shadow.refresh_carry` / `core_targets`, which feed `hl_core_targets.json`;
  - the testnet `stack_core` runner;
  - the mainnet pilot.

  It needs the owner's explicit go, and it ships OFF behind a flag first.
- **Nothing here** changes a live file, signal, weight or limit, or arms anything.
- **A fail** leaves the HL_EDGE 119 restatement standing: the live carry leg has no development evidence in its live form. It does not open a test of
  any single weekday on these dates.

## Weak points known now

- **One decision a day.** The Executioner's 0.3 % no-trade band and the $10 minimum are not modelled. The seven-tranche book trades every day in
  small pieces, so live it would skip more of its trades than the Monday book: its cost here is an upper bound, and its live tracking would differ.
- **The throttle** reads the carry leg's own equity, not the whole `stack_core` book with bayes_band.
- **The vol scale's fallback** (`hl_shadow.SLEEVE_SCALE` 3.46) applies to both books until a sleeve has 30 days of record, near the panel's start.
  `pm_core_7` uses `STAGGER_SCALE` 3.75 there. Whether any scored day falls inside those 30 days depends on the panel's first day, which was not read
  here.
- **324 days is short.** A single book's Sharpe has a standard error of about 1. The two books are highly correlated, so their difference is measured
  more tightly than either Sharpe, but condition 1 is still noisy.
- **The control** draws its days from a seeded generator. Twenty draws give its mean to within about a fifth of its spread.
- **Volume after the bulk stats end** (2026-04-03) is candle volume, as in cap_study, so the universe's floor is looser on part of the holdout.

## One cluster

One cluster, one trial. Trial count 301 at this writing (`apex/trials.py`). It goes to 302 when merged.

## Data on the PC

cap_study's, through `cap_study.load_history`:
- `data/hl/stats/*.parquet`
- `data/hl/d1/<coin>.parquet`
- `data/hl/funding_recent/<coin>.parquet`
- `data/universe/<COIN>USDT.parquet` (the Binance funding behind the signal)

The bayes_band bars in `data/lab` are loaded by that function but not used here.

Trial count goes to 302.

### Capacity: second measurement, 2026-11-21 (16 days of tape)

`python -m apex.hl_capacity` with `hl_core`'s targets as of 2026-11-19, 33 of 33 markets on tape (median 19,411 snapshots each). Slippage
per side for building every position in one sweep, against the 3.36 bp the backtests assume:

| Equity | Cost bp | 95th pct bp | Largest leg vs day volume | Result |
|---|---|---|---|---|
| $50k | 1.15 | 3.05 | 0.06 % (TRX) | ok |
| $100k | 1.60 | 3.64 | 0.13 % | ok |
| $250k | 2.34 | 4.55 | 0.32 % | ok |
| $500k | 3.22 | 6.01 | 0.64 % | HYPE perp and @107 too thin for the recorded 20 levels |
| $1m | 4.16 | 7.34 | 1.29 % | the same, and TRX over 1 % of day volume |

Capacity on this tape: **$250k**. The owner's $100k-$205k deployment range sits inside it at 1.6-2.2 bp a side. The $500k limit is the
HYPE hedge, which `stack_core` does not carry. As before this is a worst-case one-sweep build and says nothing about edge.

### `carry_timing` (132): development build check, 2026-11-21 (NOT evidence)

Monday live form Sharpe -1.02 (-11.6 % a year, drawdown 21.8 %); seven tranches 0.66 (+9.4 %, drawdown 20.7 %), 0.07 at double cost;
random-weekday control mean 0.34 (sd 0.60). The build check reproduced the investigation's Monday sleeve Sharpe (0.01), so the holdout is
queued to open once as registered.

### `carry_timing` (132): holdout opened once, 2026-11-21 02:39 UTC: FAILS

2025-11-11..2026-09-30 (weak evidence: these dates were seen for carry). Seven tranches Sharpe 1.18 (+16.4 % a year, drawdown 10.1 %),
0.89 at double cost; Monday live form 1.14 (+10.5 %, drawdown 6.0 %); random-weekday control mean 0.88 (sd 0.62); seven less Monday
1.5 bp a day, t 0.76. Bar: four of five met; the drawdown limit of 10 % was missed (10.1 %). DSR 0.09 at 302 trials. Verdict as
registered: fails; no forward book, no live change.

Read together with cap_study (119): the weekday effect seen on development (t 3.63) did not carry into the holdout (t 0.76), so it was
most likely noise. The carry leg's live (Monday, day-late) form lost on 2024-02..2025-11 (Sharpe about -1 at 3x with the throttle) and
earned on 2025-11..2026-09 (Sharpe 1.14 at the replay's sizing): the edge is regime-dependent, not absent. Any go-live decision on the
carry leg has to rest on that split, not on either period alone.

### Rust core built on the PC, 2026-11-21

`rust_build` (02:39 UTC): rustc and cargo were already installed on the PC; cargo build, maturin (installed by the job), wheel, pip install
and import all passed, and the parity check against the Python kernels passed. `apex_core 0.1.0` is installed for C:\Python313. A
cp1252 decode error in the job's output reader was cosmetic; the reader now decodes UTF-8 with replacement.

## 133. `fade_cross_only`, the weekend fade on the builder markets the mainnet pilot can actually open, judged on forward weekends (one cluster, one trial; the main agent merges it and raises the count) (cluster 304, registered 2026-11-21 before any run)

Written 2026-11-21, before any run of this rule. Drafted as audit idea 5 (docs/pending/audit_fade_cross_only.md). Code: `apex/fade_cross_only.py` on the shared
engine `apex/fade_forward.py`; tests `tests/test_fade_cross_only.py`, `tests/test_fade_forward.py` (synthetic data only). `apex/hl_xyz.fade_event` gained two
optional arguments, `move` and `legs_out`; left out, they change nothing (tested on every weekend of a synthetic record, and `tests/test_hl_xyz.py`,
`tests/test_holiday_fade.py`, `tests/test_xyz_shadow.py` pass unchanged).

## What it tests

Whether `weekend_fade` (cluster 62) earns on the markets the pilot can trade. The pilot opens only cross-margin builder markets under a unified account
(`mainnet.builder_markets`: margin mode "cross", not delisted; `MainnetVenue.openable` also refuses `onlyIsolated`). 98 of 120 `xyz` markets were
isolated-only on 2026-11-08 (HL_EDGE 36), and HL_EDGE 86 names the cross set that day as CL, SILVER, SP500 and XYZ100. That subset has never been scored.

## Mechanism and counterparty

While the underlying market is shut, the builder perp's price is set by its own thin book. Weekend traders push it; at the reopen the oracle snaps to the
outside price, and the fade is paid by whoever traded the weekend move. On index and commodity markets the pressure is probably smaller (deeper books, CME
futures reopen Sunday 18:00 ET, before the fade's exit), which is why the subset needs its own number.

## Why forward only (the dates)

HL_EDGE section 11, after `night_fade` failed: "No further variants of a closed-session fade will be run on these dates, as more of them would only produce a
lucky one." The audit draft's holdout (2026-07-01 to 2026-11-06) is `weekend_fade`'s own opened holdout, and every weekend since has been read by its forward
record. So **no historical weekend is clean for this question**, and the verdict counts only weekends from Sunday **2026-11-29** (`fade_forward.FORWARD_FROM`,
the first whose Saturday reference bar opens after this registration's week). If the main agent merges this after 2026-11-28, move `FORWARD_FROM` to the first
Sunday after the merge before the first run, and write that date here.

## The rule

- **Markets:** the cross set read from `data/hl/xyz/universe.json` (the venue's `meta` per dex): dex `xyz`, not `isDelisted`, `marginMode` not "noCross" or
  "strictIsolated", `onlyIsolated` not true. Frozen at the first run into `reports/fade_cross_only_universe.json` with its hash; a later run uses the frozen
  list, reports today's beside it, and refuses an edited file. Queue the first run before 2026-11-29 so the list is fixed before the first counted weekend.
- **Book (a), the bar's:** `weekend_fade` restricted to those markets, through `hl_xyz.fade_event` exactly as `weekend_fade` calls it: the move from Saturday
  00:00 to Sunday 20:00 UTC, at least 1 %, against it from Sunday 20:00 to Monday 04:00, one times capital per weekend split by inverse 30-day volatility,
  the $1M trailing median volume floor and volatility as known on Friday, fees as recorded (growth or standard), slippage by rank with twice on the way in,
  funding charged, `delist_exit` as the forward records use it. A weekend counts once its four 4-hour stamps are finished bars and the newest bar is at least
  `STOP_CONFIRM_H` (6 h) past the exit, so no stop is left unconfirmed.
- **Book (b), reported:** the pilot's size, `stack_exec.fade_stress_scale` (a 15 % move against every leg costs at most 4 %) then `stack_exec.net_caps` at
  `NET_XYZ_CAP` 0.10 (stack_core's added sleeves are crypto only, so the builder cap acts on the fade alone).
- **One bar late:** the move read to Sunday 16:00 (`stale_info`), same entry. **Double cost:** costs x 2. Standard 9 bp fee everywhere: reported.

## The control

A random side per leg (`fade_event`'s `rng`), **200 draws**, seed 20261125, on the same weekends.

## The bar, on the forward weekends (fixed now)

Opened once by `python -m apex.fade_cross_only run --open-holdout`, refused before **26 counted weekends with at least 15 traded** (at 52 counted weekends it
opens whatever the count, and fails as under-powered if fewer than 15 traded), refused unless the build check passed, refused a second time; the opening is
written to `reports/fade_cross_only_holdout_opened.txt` before the record is read and the result kept in `reports/fade_cross_only_verdict.json`. All of, on book (a):
1. Sharpe (365, each weekend on its exit Monday, other days zero, `weekend_fade`'s scoring) above **0.5** (`hl_xyz.HOLD_SHARPE`);
2. one bar late above zero;
3. double cost above zero;
4. above the random-side control's **95th percentile**;
5. maximum drawdown within **15 %** (`hl_xyz.GUARD_FADE_DD`, cluster 74's fade cut);
6. at least 15 traded weekends.

DSR is reported at `apex/trials.py`'s count read at run time with `hl_edge.FIRM_VAR_SR`. At 26 weekends and over 300 trials the firm's DSR gate (0.90) will
not be met; that is why a pass earns only what is written below.

## What runs before the verdict

`python -m apex.fade_cross_only run`:
- **Build check:** this module's weekend loop must give `weekend_fade`'s own returns on 2025-10-13 to 2026-11-06 with every market in (returns compared to
  1e-12, never Sharpes). If not, the verdict refuses.
- **Restatement on the seen dates, labelled NOT EVIDENCE:** books (a) and (b) on the cross set, 2025-10-13 to 2026-11-06, today's cross list applied to every
  date (each market's past margin mode is not recorded: a look-ahead on the universe). It is printed because the owner's `builder` switch is a risk decision.
  **It may only argue for less risk** (switching the pilot's builder fade off); it can never support keeping or enlarging it, and it is not part of the bar.
  If the main agent judges that even this breaks section 11's commitment, call `run(restate=False)`; nothing else depends on it.
- **Forward counts:** counted and traded weekends since 2026-11-29; no return.

## What a pass would and would not justify

A pass says the pilot's builder fade, as it can actually trade, has a clean forward record; it keeps the fade a candidate on paper and goes to the owner.
A fail is a reason to switch the pilot's builder fade off (`builder: false` in state/mainnet/config.json), which is the owner's act. Nothing here changes a
live file, signal, weight or limit.

## Weak points known now

- Four or so markets; many weekends may not move 1 % on an index, so 15 traded weekends may take more than 26.
- The cross list is frozen; if the venue moves markets in or out of cross margin, the frozen book drifts from what the pilot can open (reported each run).
- Growth-mode history per market is not public (HL_EDGE 11); today's status is applied.
- Survivorship as every builder test: a market delisted before the download has no history (forward data does not have this fault).

## One cluster

One cluster, one trial. Trial count 302 at this writing; it goes up by one when merged.

## Data on the PC

`data/hl/xyz/universe.json`, `data/hl/xyz/{d1,h4,funding}/*.parquet` (what `hl_xyz.load` reads), kept current by the hourly builder-bar refresh.

Trial count goes to 303.

## 134. `fade_residual`, the weekend fade on each builder market's move net of what BTC did over the same hours, judged on forward weekends (one cluster, one trial; the main agent merges it and raises the count) (cluster 305, registered 2026-11-21 before any run)

Written 2026-11-21, before any run of this rule. Drafted as audit idea 8 (docs/pending/audit_fade_residual.md). Code: `apex/fade_residual.py` on
`apex/fade_forward.py`; tests `tests/test_fade_residual.py` (synthetic data only). Uses `hl_xyz.fade_event`'s new optional `move` argument (left out, nothing
changes; see fade_cross_only.md).

## What it tests

Whether the part of a builder market's weekend move that crypto does not explain is the part the reopen reverses. `weekend_fade` sells each `xyz` market's
whole move from Saturday 00:00 to Sunday 20:00 UTC. Part of it is common weekend risk appetite, visible in crypto, which trades all weekend; that part may be
real news the reopen keeps. Not tested before: `bn_fade` (112) and cluster 113 compared the fade with Binance's weekend prices of the same underlyings; neither
split the move into a crypto-explained part and a residual. The stale variant changes the time the move is read, not the signal.

## Mechanism and counterparty

Weekend traders in thin builder books are paid out at the reopen by the oracle snap. Removing the BTC-beta part keeps the bet on the book's own pressure,
which the oracle reverses, rather than on the weekend's macro news, which the reopen may confirm.

## Why forward only

As for `fade_cross_only`: HL_EDGE section 11 rules out further closed-session variants on the dates `weekend_fade` read (2025-10-13 to 2026-11-06), and the
weekends since were read by its forward record; the fade grid's PBO is already 0.6 (reports/stress_committee_20261121T011026Z.md). The verdict counts only
weekends from Sunday **2026-11-29** (`fade_forward.FORWARD_FROM`; move it to the first Sunday after the merge if merged after 2026-11-28).

## The rule

- **BTC:** Hyperliquid's BTC perp from the crypto book's hourly cache `data/live_hl/BTC_1h.parquet` (closed bars only, about 200 days kept, topped up every
  paper tick). BTC at a 4-hour stamp's close is the close of the hourly bar labelled stamp + 3 h.
- **Beta:** for each market c and weekend, the OLS slope of c's 4-hour log returns on BTC's over the bars stamped in (ref - 60 days, ref], each known at its
  bar's close, so the last is the bar closing at the reference price (Saturday 00:00). Only bars where both have a return, at least **120** of them (a third of
  360), else beta 0 (the market's own move, as the plain fade; the share of such legs is reported). Clipped to **[-1, 2]**.
- **Move:** `move_c = ln(C_c(info) / C_c(ref)) - beta_c x ln(BTC(info) / BTC(ref))` at `weekend_fade`'s own ref (Saturday 00:00) and info (Sunday 20:00).
- **Then `hl_xyz.fade_event` unchanged** with `move_c` as its signal: the 1 % threshold on |move_c|, inverse volatility, fees, slippage (twice on the way in),
  funding, `delist_exit`, one times capital. The legs are builder markets only; nothing in BTC is traded.
- **Weekends:** as `fade_cross_only` (four finished stamps, the newest bar 6 h past the exit), and BTC at ref and info. A weekend without BTC is left out of
  every book here, the plain fade included, so all books count the same weekends.
- **One bar late:** the move (and BTC's) read to Sunday 16:00. **Double cost:** x 2. Standard fee: reported.

## The control

The plain `weekend_fade` on the same weekends, which must be beaten; and a random side per leg through this book, **200 draws**, seed 20261126.

## The bar, on the forward weekends (fixed now)

Opened once by `python -m apex.fade_residual run --open-holdout`, with the same guard as `fade_cross_only` (26 counted weekends with 15 traded, or 52; the
build check passed; not opened before; recorded in `reports/fade_residual_holdout_opened.txt` first; kept in `reports/fade_residual_verdict.json`). All of:
1. Sharpe (365, `weekend_fade`'s scoring) above **0.5**;
2. above the **plain fade's Sharpe** on the same weekends;
3. one bar late above zero; 4. double cost above zero;
5. above the random-side control's **95th percentile**;
6. maximum drawdown within **15 %**; 7. at least 15 traded weekends.
DSR reported at the run-time trial count; not expected to clear 0.90.

## What runs before the verdict

`python -m apex.fade_residual run`: the build check, returns only, on the seen dates: (i) the loop equals `weekend_fade`; (ii) with every beta set to 0 the
residual book equals the plain fade on the weekends that have BTC (to 1e-12), so the only difference the rule makes is the beta term. Then the forward counts.
No Sharpe of this rule is computed on a seen date.

## What a pass would and would not justify

A paper book beside `weekend_fade`, scored forward; replacing the live fade's signal would be a written proposal to the owner, shipped OFF behind a flag.
Nothing here changes a live file.

## Weak points known now

- About 26 weekends; a 60-day beta of a young market is noisy, and many markets will fall back to 0 in their first two months.
- The beta is estimated on all 4-hour bars, weekend bars included, so a market's past weekend pressure is partly in its own beta.
- BTC stands for crypto risk appetite; ETH or a basket might explain more. Only BTC is registered.
- The BTC cache keeps about 200 days, so a run long after the record would need it intact.

## One cluster

One cluster, one trial. Trial count 302 at this writing; it goes up by one when merged.

## Data on the PC

`data/hl/xyz/*` (what `hl_xyz.load` reads) and `data/live_hl/BTC_1h.parquet` (the crypto paper book's feed).

Trial count goes to 304.

## 135. `fade_index_hedged`, the weekend fade held at its stress size with its US single-stock net hedged in `xyz:XYZ100` instead of cut, judged on forward weekends (one cluster, one trial; the main agent merges it and raises the count) (cluster 306, registered 2026-11-21 before any run)

Written 2026-11-21, before any run of this rule. Drafted as audit idea 10 (docs/pending/audit_fade_index_hedged.md). Code: `apex/fade_index_hedged.py` on
`apex/fade_forward.py`; tests `tests/test_fade_index_hedged.py` (synthetic data only). Uses `hl_xyz.fade_event`'s new optional `legs_out` argument.

## What it tests

Whether bounding the fade's market exposure with an index hedge, rather than by shrinking the whole fade, gives more return at no worse risk. In stack_core
the fade is stress-sized (`stack_exec.fade_stress_scale`, x 0.267 at one times capital) and then cut by `stack_exec.net_caps`' 0.10 net builder cap, because
its legs lean one way (69 % sold after a rise, HL_EDGE 15). On 2026-11-15 the testnet's fade legs summed to about 0.07 gross, about 7 % of the size scored.
Not tested before: `stack_guard` (74) and the `multi_fade` levels change size; nothing hedges the net.

It also answers a mechanism question: if the fade's edge is the whole market's weekend move snapping back, the hedge removes it; if it is each book's own
pressure, the hedge keeps it.

## Mechanism and counterparty

The fade's counterparties are as before (weekend traders in thin builder books, paid out by the oracle snap). The hedge leg is a cross-margin index perp
(`xyz:XYZ100`, openable on mainnet, HL_EDGE 86), held over the same window.

## Why forward only

As for `fade_cross_only` (HL_EDGE section 11's commitment; the weekends since 2026-11-06 were read by the plain fade's forward record). Counted weekends start
Sunday **2026-11-29** (`fade_forward.FORWARD_FROM`).

## The rule

The legs are `weekend_fade`'s (one times capital, through `hl_xyz.fade_event`, `delist_exit` on), times `fade_stress_scale`. Then:
- **capped (the comparator, as stack_core holds it):** `net_caps` on the stress-sized legs: the whole fade scaled so |net builder exposure| <= 0.10.
- **hedged (the rule):** the US single-stock legs keep their stress size; minus their net is held in `xyz:XYZ100` from Sunday 20:00 to Monday 04:00 UTC at
  XYZ100's fee, slippage by rank (twice on the way in, as every leg) and funding as paid. The other legs (indices, commodities, FX, ETFs, non-US shares) keep the
  0.10 net cap on their own net, as no index perp hedges them. XYZ100's own fade leg, if it has one, is netted with the hedge and pays cost on the net position.
  A weekend without an XYZ100 price at entry and exit is held as the capped book (counted, reported).
- **stress (reported):** the stress-sized legs with no cap and no hedge.
- **US single stocks:** `hl_angles.stock_columns`, less `venue_calendar.NOT_US_STOCK` and `hl_xyz.NIGHT_LOCAL`. Both lists are readings of the names, unverified.
- **One bar late:** the move read to Sunday 16:00. **Double cost:** every leg's cost and the hedge's x 2. Standard fee: reported.

## The control

The capped book on the same weekends (the comparison the bar is about), and a random side per leg through the hedged construction, **200 draws**, seed 20261127.

## The bar, on the forward weekends (fixed now)

The draft's "Sharpe above the capped book's at a matched worst weekend" is degenerate (scaling moves no Sharpe and matches the worst weekend by construction),
so it is replaced here, before any run, by conditions that each say something. Opened once by `python -m apex.fade_index_hedged run --open-holdout`, with
the same guard as `fade_cross_only` (recorded in `reports/fade_index_hedged_holdout_opened.txt` first; kept in `reports/fade_index_hedged_verdict.json`). All of:
1. hedged Sharpe above the **capped book's** on the same weekends;
2. hedged mean weekend return above the capped book's (the point of the change is more return at bounded net);
3. hedged Sharpe above **0.5**;
4. hedged worst weekend no worse than **-4 %** of equity (`FADE_STRESS_LOSS`, the budget the stress sizing exists to keep);
5. one bar late above zero; 6. double cost above zero;
7. above the random-side control's **95th percentile**; 8. at least 15 traded weekends.
DSR reported at the run-time trial count; not expected to clear 0.90.

## What runs before the verdict

`python -m apex.fade_index_hedged run`: the build check on the seen dates, returns and positions only: the loop equals `weekend_fade`; the stress book equals
`weekend_fade` x 0.2667 on every traded weekend; on every hedged weekend the US single-stock legs plus the hedge net to zero and the remaining net is within
0.10. Then the forward counts. No Sharpe of this rule is computed on a seen date.

## What a pass would and would not justify

A written proposal to replace the fade's net cap with the index hedge in `stack_exec`, shipped OFF behind a flag, with the owner's go. A pass alone changes nothing.

## Weak points known now

- The hedge costs a round trip every weekend, and XYZ100's oracle is shut at the same time as the stocks', so its own weekend move is part of what it pays.
- XYZ100 is a Nasdaq-100 proxy; a stock outside it is hedged with the wrong index.
- The US-stock list is a reading of names.
- 26 weekends; the worst-weekend condition can be decided by one event.

## One cluster

One cluster, one trial. Trial count 302 at this writing; it goes up by one when merged.

## Data on the PC

`data/hl/xyz/*` (what `hl_xyz.load` reads), including `xyz:XYZ100`'s 4-hour bars and funding.

Trial count goes to 305.

## 136. `dispersion_rev`, a one-day cross-sectional reversal on Binance perps taken only on unusually dispersed days (one cluster, one trial; the main agent merges it and raises the count) (cluster 307, registered 2026-11-21 before any run)

Written 2026-11-21, before any run of this rule. From the idea generator's queue (`return_spread_rev`, state/ideas/20261121T010414Z_tandem.json, lens
market_structure_shape), tightened here. Code: `apex/dispersion_rev.py` (`python -m apex.dispersion_rev run [--open-holdout]`); tests
`tests/test_dispersion_rev.py` (synthetic data only).

## What it tests

Whether the 30 most liquid Binance perps' worst performers of a day outperform its best performers the next day, on the days when that day's returns are
unusually dispersed.

## Mechanism and counterparty

Short-term reversal is the return to supplying liquidity: whoever takes the other side of a day's extreme buying or selling is paid when the pressure
relaxes, and the pay is largest when liquidity is scarce and dispersion high (Nagel 2012, "Evaporating Liquidity"). The counterparty is the trader who chased
or dumped the day's extreme mover and pays the move back.

## What was done before (why this is new, and why a fail is expected)

`weekly_reversal` (53, 7-day, every Monday) failed at -0.95; `hl_reversal` (99) failed; 7-day reversal was one input of `alpha_pool` (85). All are
unconditional and weekly. `alt_weekend` (83, Sunday-to-Monday reversal on the 50 largest) beat a random signal but lost to cost (-0.25). No study conditioned a
one-day reversal on dispersion. The `alt_weekend` result says cost is the likely killer; the test is cheap and clean.

## The rule (every number a constant in the module)

- **Data:** `data/universe` (Binance USD-M daily close, quote volume, funding sum, delisted coins included) by `broad.load_universe`. A bar is labelled by its
  open; day t's close is the price at 00:00 UTC of t+1.
- **Universe:** `broad.eligible(P, Q, 30)`: the 30 most liquid by 30-day median quote volume known the day before, with 60 days of prices. (The idea's 7-day
  volume is replaced by the repo's standard list.)
- **Return:** r_t = ln(P_t / P_{t-1}). **Dispersion:** D_t = cross-sectional standard deviation of r_t, with at least 20 coins.
- **Trigger:** D_t > **1.5** x the mean of D over t-30..t-1 (at least 20 defined; t itself excluded).
- **Position:** at a trigger day's close, long the **3** lowest r_t and short the 3 highest (ties by column order), inverse 30-day volatility through t-1,
  scaled so summed |w| x daily vol = `broad.RISK_UNIT`; held for day t+1 only; flat on other days. A coin with no price on t+1 is not entered
  (`hl_multi.weights`' hindsight rule for delistings, as every book on this record).
- **Accounting:** `hl_multi._net`'s (taker 5 bp plus 2, 5 or 10 bp of slippage by liquidity rank on every change of weight; funding as paid on t+1), with the
  slippage table computed once (held equal to `_net` in the tests; the first entry's cost, which `_net`'s start leaves out, is kept here).
- **One day late:** the same weights a day later. **Double cost:** costs x 2.

## The controls

1. **Random picks:** on the same trigger days, 3 long and 3 short drawn at random from the same candidates, same sizing; **30 draws**, seed 20261128. Mean
   at or below zero (the repo's placebo).
2. **Random days:** the rule itself on as many days drawn at random from the period's non-trigger days with a defined D; **100 draws**, seed 20261129. The
   rule must beat its **95th percentile**, so the dispersion condition, which is the idea, has to matter.

## The bar, on development (2022-03-01 to 2024-12-31, `hl_multi`'s dates; every input cut at 2024-12-31)

All of: Sharpe (365, every day of the period, flat days zero) above **0.75**; one day late above zero; double cost above zero; random-picks mean at or below
zero; above the random-days 95th percentile; the block-bootstrap 95th-percentile drawdown under **25 %** (`PORTFOLIO_GATES`) with the book put at 10 % annual
volatility by **one constant** fixed on development (no vol targeting, as cluster 81 said of event books); at least **30** trigger days and **100** trades.
DSR is reported at `apex/trials.py`'s count read at run time.

## The holdout

2025-01-01 to 2026-09-30, never read for this question (these dates were seen by other rules on this record, among them 7-day reversal inside `alpha_pool`).
Opened **once** by `python -m apex.dispersion_rev run --open-holdout`: refused unless development passed, refused a second time, recorded in
`reports/dispersion_rev_holdout_opened.txt` before it is read, kept in `reports/dispersion_rev_holdout.json`. The replay starts in 2021-12 so every
feature is warm; it is scored on the holdout dates, with development's volatility constant. It survives on the same bar with Sharpe above **0.5**.

## What a pass would and would not justify

A forward paper book, nothing more. Binance futures are not an execution venue here, so trading it would also need a check on this venue's coins and the
owner's go. Nothing here changes a live file, signal, weight or limit.

## Weak points known now

- Daily closes: the reversal is measured close to close at 00:00 UTC; a bounce in the last print is not removed (the late check partly shows it).
- A one-day hold pays a full round trip per trigger day on 6 legs; the rule lives or dies on cost.
- The delisting mask reads whether tomorrow has a price (hindsight, as the rest of this record).
- Trigger days cluster in crashes; holdout and development may hold different numbers of them.

## One cluster

One cluster, one trial. Trial count 302 at this writing; it goes up by one when merged.

## Data on the PC

`data/universe/*.parquet` (close, qvol, funding per Binance perp; what `broad.load_universe` reads; ends 2026-09).

Trial count goes to 306.

## 137. `carry_sameday`, the live carry fed the same-day Binance funding through Hyperliquid's own `predictedFundings` reply (cluster 308, registered 2026-11-21 before any run)

Status: **draft from the audit of 2026-11-21 (docs/audit/parts/strategies.md, idea 1). Not registered, not run, no trial counted.** The main
agent merges it into HL_EDGE and raises the count if the owner wants it.

## Why

- cap_study (HL_EDGE 119) found the carry leg as it trades live has no development evidence. The live signal is Binance funding over 7 days
  **known one day late** (`hl_shadow.refresh_carry`: `known = B.rolling(7, min_periods=5).sum().shift(1)`), because the PC cannot reach
  Binance's live API. It rebuilds the rate from the premium files, which appear a day later.
- The registered carry record (clusters 43-45, 51) used the **same-day** signal: the three settlements of day t, all settled by t+1 00:00.
  That signal is the only one with development evidence, and nothing here could read it live.
- Hyperliquid's own info API already answers it. `{"type": "predictedFundings"}` returns, per coin, `HlPerp`, `BinPerp` and `BybitPerp`
  entries. `apex/venue_recorder.read_hyperliquid` (venue_recorder.py:150-163) already calls it every pass and throws the `BinPerp` entry away
  ("only Hyperliquid's own is this venue's", line 157). The source is not DNS-filtered and not the Binance archive.
- Not dead in HL_EDGE: no study has used an observable same-day Binance rate. `venue_blend` (125, the mean of Binance and HL funding) and
  `carry_fill` (129, HL funding for coins Binance lacks) both failed, but both kept Binance's own same-day rate as the reference. This test
  keeps it too and changes only how it is observed.

## Mechanism and counterparty

The same as the registered carry. Leveraged traders pay to hold crowded positions on Binance, and the crowded coins then mean-revert in
price. The stress replay (reports/stress_committee_20261121T011026Z.md, "where the money comes from") puts most of the carry's return in the
long leg's price (+23 % a year) rather than in funding (+5.5 %). A day of staleness matters because crowding unwinds within days.

## Data

- **Have:** the carry panel (data/hl/live), the Binance archive (data/universe, funding_raw) and the premium cache.
- **Need:** a recorder change, shipped in SHADOW. `read_hyperliquid` also appends each `BinPerp` and `BybitPerp` entry (rate,
  `nextFundingTime`, `fundingIntervalHours`, read time) to its own file, `data/venues/hl_predicted/<day>.jsonl`. Nothing reads it to trade.

## The rule

**Phase A, a measurement with no trial, 28 days.** For each coin and each Binance settlement S, take the last `BinPerp` prediction read
before S and compare it with the settled rate (Binance archive, `funding_raw`, read when published).

- Report the correlation, the mean absolute error and the coverage by coin and by funding interval (8h and 4h coins apart).
- Also report the day-level 7-day sum that the carry ranks on, set against the settled sum and against the current premium rebuild.
- **Gate to phase B:** a rank correlation of at least 0.95 between the predicted and settled 7-day sums across the top 65, on every day, and
  coverage of at least 90 % of the carry's coins. If the gate fails, phase B is not run and the result is recorded.

**Phase B, forward only, one cluster.** Two 1x sleeves on `hl_shadow.refresh_carry`'s live inputs, both scored by `hl_shadow.carry_score`:

- `carry_sameday`: the signal at day t's close is minus the 7-day sum through day t of the predicted-at-settlement rates.
- the live Monday form, unchanged, as the comparison.

Both use the same Monday rebalance, universe (`carry_universes`), inverse-vol weights, `sleeve_scale`, costs and delisting rule. The first
scored day is the first UTC day after the main agent switches it on, and it is written in the first record.

## Control

The same book with the predicted signal shifted one day: the live lag, on the same source. This isolates the value of the day from any
difference in the source.

## Bar

- Read at 26 weeks; it decides nothing then.
- **Decision at 52 weeks:** the same-day sleeve passes `hl_shadow.verdict_carry` (weekly t >= 2, mean above zero).
- Its Sharpe is above both the live Monday form's and the shifted control's.
- The paired daily difference (same-day less Monday) has a positive mean with a Newey-West t of at least 2 (lag 7, because the positions are
  held a week).

## What a pass would justify

A written proposal to feed `hl_core_targets.json` from the same-day signal, shipped OFF behind a flag first, with the owner's go. Until then
nothing traded changes.

## Weak points

- `predictedFundings` is a prediction. Late in Binance's window it should be close to the settled rate. Phase A measures this rather than
  assuming it.
- If the reply misses a coin, that coin has no signal. Phase A reports coverage.
- 52 weeks is long, and the carry earned almost all of its whole-record Sharpe (0.69) in 2026, so the forward year carries a regime risk.

## One cluster

Phase A is a measurement and adds no trial. Phase B is one cluster: the trial count goes to the count at merge plus one.

## Forward rules (registration, written 2026-11-21 before any data exists; code `apex/fund/paper_ideas.py`, tests `tests/test_paper_ideas.py`)

- **Data.** From 2026-11-21, `apex/venue_recorder.read_hyperliquid` adds `bin_rate`, `bin_next_ms` and `bin_interval_h` to each
  Hyperliquid row, plus the same fields for Bybit. They come from the same `predictedFundings` reply and are null where the reply has
  no entry.
  - This uses one file, not the separate `data/venues/hl_predicted/` file the draft named.
  - **The reply's shape is unverified.** It was taken from the repo's test fixture, not from a live reply. An entry of an unknown shape
    is counted in the run log (`xv.unknown`, with one sample) and is never written as a rate.
  - First check on the PC: the `_runs/` line's `xv.bin` should be about the number of coins Binance lists.
- **Switch.** OFF until `python -m apex.fund.paper_ideas enable carry_sameday` writes `state/fund/paper_ideas/ENABLED_carry_sameday`.
  `carry_sameday_start.json` records the switch time. Nothing before it is counted.
- **Signal.**
  - For each coin and Binance settlement S, take the last prediction read before S, and only if it was read within 2 hours of S.
  - Sum these per UTC day of S. The 00:00 settlement belongs to the day it opens, as in data/universe.
  - A day counts only when every settlement of that day has a prediction: 24 / interval of them. The interval is the reply's, else the
    coin's own spacing, else 8 hours.
  - The signal at day t's close is minus `rolling(7, min_periods=5)` of those sums through day t, with no lag, on hl_shadow's frozen
    lists (`carry_universes`).
- **COLLECTING until 7 recorded days.** A recorded day is one where at least one coin's day is complete. The signal is blank before the
  7th recorded day.
  - The books enter at the first Monday close on or after max(7th recorded day + 1, switch day). The extra day lets the shifted
    control be whole too.
  - The first scored day is the day after that Monday. `read_on` and `decide_on` count from it, and the summary records them.
- **Books.** All are 1x, built with `hl_shadow.carry_weights` (Mondays, top and bottom third of 50, inverse vol, the 5e5 floor) and
  scored with `hl_shadow.carry_score`. Costs are 4.5 bp plus 2 or 6 bp, net of Hyperliquid funding, and the entry is charged on the
  first scored day.
  - `carry_sameday`: the signal above.
  - `carry_sameday_monday`: the live form, read from hl_shadow's caches exactly as `refresh_carry` builds it (tested equal).
  - `carry_sameday_shifted`: the control, the predicted signal one day late.
- **Phase A** runs beside the record from the first recorded day. It compares against Binance's settled rates in `data/funding_raw`,
  which only `python -m apex.cap_switch download` refreshes; the archive publishes a month after the month ends.
  - It is decided on the first 28 days that have a comparison. PASS needs a rank correlation of at least 0.95 between the predicted and
    settled 7-day sums, across that day's list of at least 15 coins, on every one of those days, and coverage of at least 90 %.
  - **Change from the draft.** Phase B is recorded from the start instead of waiting for phase A, so no forward day is lost. If phase A
    FAILS, the verdict is VOID: the record goes on and is never judged.
- **Read** at 26 weeks; it decides nothing.
- **Decide** on the first 364 scored days. CANDIDATE needs all of these:
  - `verdict_carry` gives CANDIDATE (weekly t >= 2, mean above zero);
  - its Sharpe is above both the Monday book's and the shifted control's;
  - the paired daily difference (same-day less Monday) has a Newey-West t, lag 7, of at least 2.

  Otherwise FAILED. Later days decide nothing.
- **One cluster, one trial.** The count goes to the count at merge plus one.

Trial count goes to 307.

## 138. `carry_glide_late`, cluster 130's daily rebuild and 25 % glide on the live, one-day-late signal (forward only) (cluster 309, registered 2026-11-21 before any run)

Status: **draft from the audit of 2026-11-21 (idea 7). Forward only, because every historical date has been seen for carry. One cluster.
Not run.**

## Why

- `carry_daily` (cluster 130, HL_EDGE 18) rebuilt the carry target every close and traded 25 % of the way each day. Its premise: "a forecast
  of funding decayed fast when late, so the signal may be worth acting on sooner".
- It scored 1.49 in development against `carry_wide`'s 1.60 on the **same-day** signal, so it failed its must-beat.
- The live signal is a day late (HL_EDGE 119). On that signal, cap_study's weekday table, which is not evidence, swung from Sharpe 0.01
  (Monday) to 1.42 (Tuesday). That much sensitivity to the rebalance day points to noise around a slow signal, which a daily glide averages
  away by construction.
- carry_timing (132) tested the other smoothing, seven 1/7 weekday tranches. It failed its holdout on one condition only: maximum drawdown
  10.11 % against 10 %.
- After that failure no weekday rule may be tried on these dates, so this is **forward only**. It is not a single-weekday pick.
- Not dead in its live form: cluster 130 was never run on the late signal.

## Mechanism

As the carry. The glide spreads the entry over about four days, so the book never holds a single day's stale ranking in full.

## The rule (forward, from the first UTC day after the main agent wires it)

- Signal: `hl_shadow.refresh_carry`'s, unchanged (one day late).
- Target at each close: `hl_shadow.carry_weights(signal, P, V, days=tuple(range(7)))`, which gives the full target every day.
- Held: `h_t = h_{t-1} + 0.25 * (target_t - h_{t-1})`, `hl_pool.trade_slowly`'s rule at 0.25.
- Scored by `hl_shadow.carry_score` at 1x, and by `sleeve_scale` for a 10 % vol copy.

## Comparisons (same days, same inputs)

- The live Monday form.
- The seven-tranche book (`pm_core_7`'s carry, or carry_timing's wiring).

## Bar

- Read at 26 weeks; it decides nothing then.
- **At 52 weeks:** `verdict_carry` passes (weekly t >= 2, mean above zero), and the Sharpe is above the Monday form's.
- The paired difference has a Newey-West t (lag 7) of at least 2.

## Weak points

- It overlaps with carry_timing's forward record (HL_EDGE 132 part 2) if that is wired. Both run, and the reading compares them, so neither
  is chosen after looking.
- 52 weeks.

## Forward rules (registration, written 2026-11-21 before any run; code `apex/fund/paper_ideas.py`, tests `tests/test_paper_ideas.py`)

- **Switch.** OFF until `python -m apex.fund.paper_ideas enable carry_glide_late` writes
  `state/fund/paper_ideas/ENABLED_carry_glide_late`. `carry_glide_late_start.json` is written once and holds:
  - when it was switched on;
  - the first scored day, the UTC day after the switch;
  - `read_on`, the first scored day plus 26 weeks;
  - `decide_on`, the first scored day plus 52 weeks.

  Every book enters at the close of the switch day, and that entry's cost is charged on the first scored day.
- **Signal.** The live form, read from hl_shadow's caches, never refetched or rewritten: minus the 7-day sum of the premium rebuild,
  known a day late, on the frozen lists. A test checks it equals `hl_shadow.refresh_carry`'s.
- **Correction to the draft, made before any run.** `carry_weights(..., days=tuple(range(7)))` is not "the full target every day". It is
  the seven-tranche book: each weekday's target held for a week, averaged.
  - Cluster 130's daily rebuild is `carry_weights`' own construction without the weekday step (`paper_ideas.daily_target`).
  - A test checks it equals `carry_weights` on every Monday.
- **The glide.** `h_t = h_(t-1) + 0.25 (target_t - h_(t-1))`, run from the panel's first day, so the book is warm when it enters.
  - A coin with no price that day is closed, the forward delisting rule.
  - It does not use `hl_pool.trade_slowly` as it stands, because that looks at the next day's price and zeroes the newest day forward.
- **Comparisons.** Both are entered on the same day and scored the same way:
  - `carry_glide_late_monday`, the live Monday form;
  - `carry_glide_late_seven`, the seven-tranche book.
- **Scoring.** 1x, `hl_shadow.carry_score`. Costs are 4.5 bp plus 2 or 6 bp on every day's trade, net of funding. The 10 % vol copy
  (`net_vol10`, `sleeve_scale`) is reported only.
- **Read** at 26 weeks; it decides nothing.
- **Decide** on the first 364 scored days. CANDIDATE needs all of these:
  - `verdict_carry` gives CANDIDATE (weekly t >= 2, mean above zero);
  - its Sharpe is above the Monday book's;
  - the paired daily difference (glide less Monday) has a Newey-West t, lag 7, of at least 2.

  The seven-tranche Sharpe is reported beside it and is not part of the bar. Otherwise FAILED. Later days decide nothing.
- **One cluster, one trial.**

Trial count goes to 308.

## 139. `pilot_twin`, a forward paper record of exactly the book the mainnet pilot would hold (a forward record, no trial; registered 2026-11-21)

Status: **draft from the audit of 2026-11-21 (idea 3; findings S01 and S03). Forward only, no trial (a record, not a search). Not run.**

## Why

The pilot's configuration (`state/mainnet/config.json`):

- runner `stack_core`;
- carry `MAINNET_CORE_CARRY_MULT` 3.0, behind the throttle;
- `MAX_COIN` 5 %, 2x gross;
- builder markets on;
- exchange stops by weight;
- no hedge.

Today's file, put through `desk/risk.review` with these limits:

- 27 of the 32 carry legs are clipped to the 5 % cap.
- Gross is 1.53 (net -0.003). The 2x gross cap does not bind.
- So the pilot's carry is in effect an **equal-weight, dollar-neutral** top-and-bottom-thirds book.

The testnet's `stack_core` is a different book:

- carry at 5x with inverse-vol weights;
- gross 4.17, net -0.46 (from the same file);
- 6x gross and 125 % a coin.

So the testnet's forward record is not a record of the pilot's book. Nor is cap_study's development run (or carry_timing's holdout): there
the throttle held the book at 0.6-0.9 gross on almost every day (630-647 of 649 development days and 324 of 324 holdout days), a path the
pilot cannot be on, because it stops at a 10 % drawdown.

The pilot therefore has **no record at its own size and shape**. The dry run (`state/mainnet/dry_run.json`, 2026-11-20 05:17) predates the
switch to `stack_core`: it shows "mainnet carry at 1.50x".

## The record (no new signal)

- Each hourly tick, call `mainnet.run_kwargs(cfg)` with the pilot's own `config.json`, through `stack_exec.run`, on a paper venue.
- The paper venue charges the tiered cost (4.5 bp + 2 or 6 bp, as `carry_score`), not the flat 6.5.
- It refuses what the live venue refuses: isolated-only and delisted markets (`MainnetVenue.openable`'s rule) and orders under $10. Equity
  starts at $5,000.
- Its own folder: `state/hl_core_exec/pilot_twin`, with its own `risk.json`. The throttle and the 10 % and 3 % stops act on it as they would
  live. A trip is recorded, the book stays flat for 24 hours, then restarts from a fresh peak, and every trip is counted.
- Stored daily from the journal's equity at the last pass before 00:00 UTC, never rewritten. This is the `xyz_shadow.append_days` contract.

## Reported

- Daily net and drawdown.
- Trips.
- Gross, net and legs at the cap.
- Turnover and skipped orders (under the minimum, not openable).
- The carry's realised multiplier after clipping.
- The paired daily difference against the testnet `stack_core` paper book, scaled to the same gross.

## Bar

A record, not a test, so there is no pass or fail. Its use: before the pilot is armed, the owner reads at least 8 weeks of it. Fewer than
90 % scored days counts as a short record, as in the copy_book fix S05. The owner also reads its trips beside the testnet book's.

## Weak points

- Paper fills at the mid plus a flat tiered cost. The `twin_exec` rehearsal (HL_EDGE 91) is the model for real books if wanted.
- Rounding at $5,000 is modelled only through the $10 minimum.

## Forward rules (registration, written 2026-11-21 before any run; code `apex/fund/pilot_twin.py`, tests `tests/test_paper_ideas.py`)

A record, not a trial: no pass or fail, and the trial count does not change.

- **Switch.** OFF until `python -m apex.fund.paper_ideas enable pilot_twin`, which writes `state/fund/paper_ideas/ENABLED_pilot_twin`
  holding the time it was switched on. The first pass afterwards writes `pilot_twin_start.json` once and never again. It holds:
  - when it was switched on;
  - the first scored day, the UTC day after the switch;
  - the read date, 8 weeks after the first scored day.

  Switching it off (deleting the file) and on again continues the same record.
- **The book.** Each hourly tick from the first scored day calls `mainnet.run_kwargs(mainnet.config())` through `stack_exec.run`,
  `built=(TwinVenue, mainnet.NoSpot)`, in `state/hl_core_exec/pilot_twin`, which has its own `risk.json`, journal and lock.
  - The only change from the pilot is the carry hook's book folder, so the drawdown throttle reads this book's peak, not
    `state/mainnet/book`.
  - Every limit is read from `mainnet.py` when the pass runs. Today that is runner `stack_core`, `MAX_GROSS` 2.0, `MAX_COIN` 0.05,
    `MAX_TURNOVER` 4.0, carry `MAINNET_CORE_CARRY_MULT` 3.0 times the throttle, no hedge, 10 % and 3 % stops. A test fails if any of
    them is copied.
  - A later change to config.json or mainnet.py is followed, because the record twins the pilot. Each mark names the runner.
- **The venue.** `stack_exec.FundedPaperVenue` with the following:
  - fills at the mid, at `execution.tiered_cost_bp`;
  - Hyperliquid's settled funding;
  - sized on min(equity, cap), with the uncapped value given to the limits (`limit_equity`);
  - it starts at `cap_usd` ($5,000).

  It refuses openings in isolated-only or delisted markets (`margin_modes`), in builder markets outside
  `mainnet.builder_markets(UNIFIED, ...)` (BUILDER_OFF is honoured), and openings under `mainnet.MIN_ORDER_USD`. Reductions always go.
- **Trips.** A 10 % or 3 % trip flattens the book and holds it flat. After 24 hours the trip is cleared and the book restarts from a
  fresh peak. Every trip and every clearing goes in `pilot_twin_trips.jsonl`.
- **The record.** Each pass appends a mark to `pilot_twin_marks.jsonl`:
  - equity;
  - gross, net, legs, and legs at the cap;
  - turnover;
  - orders not openable or under the minimum;
  - the carry note;
  - the testnet `stack_core` paper book, marked at the same prices.

  A day's close is the last mark before 00:00 UTC, if it is within 3 hours of midnight. `pilot_twin_daily.parquet` holds `net` against
  the previous close, which is $5,000 before the first day, so the entry is charged. `span` gives the days a move covers when a close is
  missing. A stored day is never rewritten.
- **Read.** At 8 weeks (`read_on`) the status is READ DUE if scored days are at least 90 % of calendar days, and SHORT RECORD if not.
  Before that it is RECORDING. Reported with it:
  - total, drawdown, Sharpe and trips;
  - the paired daily difference against the `stack_core` paper book, scaled by the previous day's gross ratio.
- **Changes from the draft, made now before any data.**
  - The daily close comes from the twin's own hourly marks. The journal records equity only when the book trades.
  - Builder markets are read as for a unified account.
  - HALT is ignored, as in the dry run.
- **Not modelled, stated now.** The 1 % price band and the IOC's 0.5 %, the 80 % real-margin ceiling, exchange stops, the 5-minute
  limit passes, and fills worse than the mid plus the tiered cost.

### Results, 2026-11-21 05:51 UTC

- `dispersion_rev` (136): FAILS development (2022-03..2024-12): Sharpe 0.12 at 10 % vol, -1.64 a day late, -0.22 at double cost,
  below the random-days 95th percentile (0.65). Holdout stays locked.
- `fade_cross_only` (133), `fade_residual` (134), `fade_index_hedged` (135): build checks pass; the cross-margin set is frozen (first
  run 05:51 UTC, before 2026-11-29). They count forward weekends from 2026-11-29. fade_cross_only's restatement on seen dates (NOT
  EVIDENCE, risk-reducing use only) shows the cross-margin set at Sharpe 2.07 at research size (t 2.17, DSR 0.23 at 308), 0.74 with stale
  prices: it gives no reason to switch the pilot's builder fade off.
- Forward paper books switched on at 2026-11-21 05:50:54 UTC: `pilot_twin` (139), `carry_sameday` (137, COLLECTING until 7 days of
  Binance predictions are recorded), `carry_glide_late` (138).

## 140. `futures_delist_unwind`, short a coin into Binance's compulsory close of its USD-M perpetual (one cluster, one trial; the main agent merges it and raises the count) (cluster 310, registered 2026-11-21 before any run)

Written 2026-11-21 from the idea triage (docs/IDEA_TRIAGE.md, family `futures_delist_unwind`; source ideas `perp_delist_unwind` and
`delist_squeeze`). **Built 2026-11-21 (`apex/futures_delist.py`, tests `tests/test_futures_delist.py`, synthetic data only); nothing has
been run on data.** No count of these events and no return around them has been read. The build fixed no rule, date or bar; where the
text below left a choice open, the build's reading is under "Build notes" at the end, each marked as a clarification or a tightening.

## What it tests

Whether a coin falls, against BTC, between Binance's notice that it will delist the coin's USD-M perpetual and the stated time of that
delisting.

## Why it is new, and what was done before

- **C204 `warned_short`** (HL_EDGE s30) shorted coins after a monitoring tag or a **spot** delisting notice, for 14 days. It failed on its
  control: a hedged short on any thin coin over the same floor on the same days earned 0.51 against its 0.82. Its registration left
  **futures** delisting notices out, because the ones sampled gave 2 to 3 days of warning, "too short to trade" on a 14-day daily book.
- **C207 `leverage_cut`** (s32) shorted coins whose maximum leverage Binance cut. It failed the same way (control 0.63).
- **C246 `bn_listing_long`** found that a Binance listing notice is priced before the first full hour after release.

A perpetual delisting differs from both failed notices in one way that matters. The notice does not only warn and does not only cut
leverage: every open position on that contract must be closed by a stated time, or Binance settles it. Holders of the cheapest and
deepest derivatives market for the coin, and carry traders who are long spot and short the perp, all have to act in a window of a
few days. That is a forced counterparty. Whether it moves the price, and which way, is the question. The sign is fixed here as
**short**, because in a coin losing its main perp the hedges and longs that leave sell spot and perp. The opposite is not tried.

## The rule

- **Events.** Binance's CMS delisting catalog (161), every article released 2022-01-01 on, as `apex/data/notices.fetch` already reads
  it. A new parser takes titles of the form "Binance Futures Will Delist USDⓈ-M XYZUSDT Perpetual Contract(s)" (one or more tickers,
  any 1000/1M prefix as `notices.to_perp` maps it) and reads the stated delisting time from the article body
  (`notices.cached_detail`). USDC-margined, delivery, pre-market and TradFi contracts are left out. An article whose body gives no
  time is left out and counted.
- **Eligible.** The coin's USDT perp has 60 days of daily bars and a 30-day median of at least $2M a day to the day before release
  (C204's floor, `hl_notice.floor_mask`). One event per coin, its first eligible notice. A coin with a spot delisting notice or a
  monitoring tag within 14 days before is still taken, and flagged.
- **Entry.** Short the coin's perp at the open of the first full hour after `release` (floor to the hour, plus one hour), as C246
  enters.
- **Exit.** At the open of the hour that is 2 hours before the stated delisting time, or after 72 hours, whichever is first. Nothing
  is held into the settlement.
- **Hedge and size.** Fixed risk per position and a BTC hedge at its 90-day beta (limits 0.1 and 3), as `hl_more.spike_weights` sizes
  `funding_spike` and C204. The book caps at `broad.RISK_UNIT`.
- **Prices.** Binance's 1-hour USD-M klines for the event symbol and BTCUSDT from the public archive (the URL `apex/data/hourly.py`
  uses; delisted symbols are kept there). Hourly bars are open-labelled; a position entered at the open of hour H earns from H.
- **Costs.** C204's: twice `hl_multi._net`'s per-side cost on the coin (its slippage is flat outside the top 50, which flatters coins
  this thin), `_net`'s on BTC. Funding is charged as paid: the settlement-level Binance record (`data/funding_raw`, from
  `python -m apex.cap_switch download`, which starts 2023-01) for every settlement after entry and up to exit; before 2023 the day's sum
  in `data/universe`, pro-rated by hours held, on the rule and its controls alike.
- **Net per event.** -(coin return - beta x BTC return) over the hold, plus funding received by the short, less costs, at the fixed
  risk.

## Before any return is read

`python -m apex.futures_delist count` prints eligible events by period and the share of articles with no parsable time, and reads no
price. **If development has fewer than 20 events, the test stops there** and records "too few", with no trial result. The parser's
sample of titles and the count are written to `reports/futures_delist_count.txt` before any run.

## The controls

1. **C204's control, which killed both earlier notice rules.** The same number of shorts in the same hours, on other coins over the
   same floor with no notice of any kind within 14 days, with the same hold length, sized and hedged the same way. 100 draws, seed
   20261124, the draw fixed by (seed, draw, event) only.
2. **The same coin earlier.** For each event, 20 start hours drawn at random 30 to 180 days before its notice, same hold length and
   costs. This asks whether a coin heading for delisting was simply drifting down.

## The bar, on development (events released 2022-03-01 to 2024-12-31, `hl_multi`'s dates)

All of:
1. at least 20 events;
2. mean net per event above zero with t of 2 or more, events released on the same day pooled into one (notices batch coins);
3. above control 1's mean plus 2 sd, and above control 2's mean;
4. above zero with entry and exit one hour later;
5. above zero at double cost (four times `_net` on the coin);
6. scaled to 10 % annual volatility on the daily record, the block-bootstrap 95th-percentile drawdown under 25 %
   (`PORTFOLIO_GATES`), and the realised maximum drawdown under 15 %.

## The holdout (events released 2025-01-01 to 2026-09-30, opened once)

Opened only after development passed, by `python -m apex.futures_delist run --open-holdout`, which writes
`futures_delist <time>` to `reports/futures_delist_holdout_opened.txt` before reading it and refuses a second opening. Judged on
conditions 2 to 6 with no minimum count. **Which dates are clean:** these dates have been read by C204, C207 and C246 for other
notices, and by every Binance-list book; no return around a futures delisting has been computed on any date.

## Deflated Sharpe

Computed at `apex/trials.py`'s `REGISTRY_TRIALS` read at run time (302 at this writing; this draft adds one, and other drafts in
flight add more) with `hl_edge.FIRM_VAR_SR`, and recorded with the count it used. An event book of a few dozen trades cannot reach the
firm's 0.90 gate; that is stated now, so the holdout can earn at most paper.

## What a pass would and would not justify

- **A holdout pass** justifies a forward paper record, nothing else: the same rule on **Hyperliquid's** perp of the coin where
  Hyperliquid lists it (Hyperliquid candles, its own taker fee and funding), scored from the first notice after it is switched on,
  verdict at 20 forward events. Binance cannot be traded from this PC.
- **Nothing here** sends an order, changes a live book or limit, or arms anything.
- **A fail** closes Binance's notice catalog as a source of event shorts for this system (with C204 and C207). No other window, hold,
  floor, sign or crowding filter is tried.

## Weak points known now

- **Thin coins.** These are dying contracts; the cost model is C204's doubled flat slippage, not a measured book. A real exit near the
  delisting time may be worse.
- **The control may bite again.** On C204's and C207's days a hedged short on any thin coin earned; if that is a property of the period,
  this rule will fail for the same reason, and that would be the finding.
- **Release times** are the catalog's and could have been edited later. **The delisting time** is parsed from prose.
- **Hyperliquid overlap is small.** Many coins Binance delists are not listed on Hyperliquid, so a pass may leave few tradable events.
  The Hyperliquid share is reported, not gated.
- **Hourly archive coverage** for delisted symbols has not been checked on this PC.

## One cluster

One cluster, one trial. Trial count 302 at this writing (`apex/trials.py`); it goes up by one when merged.

## Data on the PC

- `data/notices/` (catalog rows and article cache from `apex/data/notices.py`); a new title parser is needed.
- `data/universe/<SYM>.parquet` (daily bars and volume, for the floor), `data/funding_raw/` (settlement-level funding).
- Binance 1-hour klines for event symbols and BTCUSDT: downloaded from the public archive (not on file for alts; BTC is in
  `data/hourly/hours`).
- `data/hl/d1/` for the Hyperliquid-listed share (reported only).

## Build notes (2026-11-21; clarifications and tightenings only, before any data was read)

Commands: `python -m apex.futures_delist fetch` (network: catalog 161 and 49 titles to `data/notices/futures_delist_rows.json`, the
bodies of the 161 notices of the registered form to `data/notices/bodies`, and the hourly archive months the events, the late check and
both controls need, into `listing_long`'s cache `data/listing_long/h1/perp`), then `count`, then `run [--open-holdout]`.

- **Catalog 49 (tightening, premise check).** The rule reads catalog 161 only. The fetch also reads catalog 49's titles, and the count
  refuses if any notice of the registered form is in 49 and not in 161: the draft's source would then be incomplete and must be amended
  before a return is read. It also refuses if 161 holds no such title at all.
- **The title form (clarification).** A title must start "Binance Futures Will Delist", name USDⓈ-M (or USDS-M, USDT-M, -Margined) and
  "Perpetual". COIN-margined, USDC-only, delivery or quarterly, pre-market and TradFi or stock titles (`notices._NOT_CRYPTO`) are out.
  Tickers are the title's XYZUSDT names (a USDC ticker beside them is dropped). The older bare form ("USDT-Margined AMB, LEVER and TLM
  Perpetual Contracts") is read as `notices.listing_coins` reads it for C246. A title naming no ticker ("Multiple ...") is left out,
  counted and printed in the count file, as are excluded titles and other titles that look like futures delistings.
- **The delisting time (clarification).** Sentences about the settlement or closing all positions first; if none gives a time, sentences
  about the delisting. Per ticker, the time in the sentences that name it if they agree on one; else the article's single such time. More
  than one, none, or a time at or before the release: no time (left out, counted).
- **Parser and archive premises (tightening).** The count refuses, before any return, if more than half the notices give no parsable
  time (the parser does not fit the articles), if more than half the eligible events lack a 1-hour archive bar at entry or exit (the
  archive does not keep these symbols here), or if any notice body is not on disk (run `fetch`).
- **Too few (clarification).** The 20-event minimum counts eligible events with archive bars at entry, exit and the late exit (presence
  only, no return).
- **Age (clarification).** The daily panel is read from 2021-01-01 so the 60 bars are counted from the coin's real history;
  `broad.load_universe`'s default start of 2022-01-01 would fail every coin on age until March 2022.
- **Sizing time (clarification).** Volatility, beta and the liquidity rank are read from the daily bar that closed last before the entry
  (`spike_weights` reads the signal day's close; this entry is intraday). The late check keeps the base sizes.
- **Hold under one hour (clarification).** An exit at or before the entry (a delisting under three hours after the release) is left out
  and counted ("too little warning").
- **The book's cap (clarification).** Each position is scaled once, at its entry, so open risk stays within `broad.RISK_UNIT`;
  positions entering in the same hour share what is left equally. The per-event statistics (conditions 2 to 5) are at full risk; the cap
  applies to the daily record (condition 6).
- **Funding (clarification and tightening).** Charged on both legs: the short receives the coin's, the BTC hedge pays BTC's.
  Per hour bar (`shock_cross.hourly_funding`): inside the span the settlement record covers, its settlements in (entry, exit]; outside
  it, the day's sum in data/universe / 24. A leg with neither is charged nothing and counted; if more than 2 % of a period's legs have
  neither, the run refuses before any return (development) or before the opening is recorded (holdout).
- **Pooling (clarification).** "Released on the same day" is the UTC release day, pooled into the mean. The same pooled mean is the
  statistic for conditions 2 to 5 and for both controls.
- **Control 1 (clarification).** "No notice of any kind within 14 days" is a monitoring tag or spot delisting (`data/notices/notices.parquet`),
  a leverage change (`leverage.parquet`, when on file) or any parsed futures delisting, released within 14 days either side of the
  event. The pool is the floor's coins on the release day, sorted; the coin is drawn from (seed, draw, release second, crc32 of the symbol)
  alone, sized and costed by its own data. A drawn coin without archive bars drops out of that draw.
- **Control 2 (clarification).** 20 distinct start hours from the hours between 180 and 30 days before the release, drawn from (seed, 2,
  the event) alone; each sized at its own start; the event's value is its placebos' mean.
- **What each period reads (clarification).** Development: releases to 2024-12-31, daily bars to that day, hourly bars and funding to
  that day + 1 day + 74 h (December's exits and late exits), notice dates to 15 days after (control 1's exclusion). The holdout the same
  from its own end. Its premises and funding are checked before the opening is recorded.
- **Trial count.** `REGISTRY_TRIALS` is 308 at the build; the run reads it when it runs.

Trial count goes to 309.

## 141. `shock_cross_section`, after a BTC shock hour, long the alts that held and short the ones that broke, for 12 hours (one cluster, one trial; the main agent merges it and raises the count) (cluster 311, registered 2026-11-21 before any run)

Written 2026-11-21 from the idea triage (docs/IDEA_TRIAGE.md, family `shock_cross_section`; source idea `shock_resilience`).
**Built 2026-11-21 (`apex/shock_cross.py`, tests `tests/test_shock_cross.py`, synthetic data only); nothing has been run on data.** No
shock hour has been counted and no return after one has been read. The build fixed no rule, date or bar; where the text below left a
choice open, the build's reading is under "Build notes" at the end, each marked as a clarification or a tightening.

## What it tests

Whether, in the hours after BTC falls sharply, alts that fell least keep beating alts that fell most.

## Why it is new, and what was done before

- **C243 `lead_lag`** (ESTATE_LEDGER task 26): BTC leads alts by about an hour; real before cost, negative after. That is a timing
  trade on the lag, not a cross-section.
- **C244 `cascade_fade`** and MASTER_PLAN's `cascade_fade` (-1.68): fading liquidation cascades fails; "cascades CONTINUE".
- **C82 `capitulation`**: long BTC and ETH after the market's large falls; -0.07.

No test has ranked coins by how they behaved in the shock and held the spread after it. The reasoning in the idea: a coin that held
in a BTC shock hour had less leverage to be liquidated; a coin that broke had more, and its liquidations are not finished. The sign
follows the cascade evidence (continuation) and is fixed here. **The opposite (buy the breakers) is not tried.**

## The rule

- **Shock hour.** An hour bar h whose BTCUSDT log return, close of h over close of h-1, is at or below log(1 - 0.025). Known at the
  close of h. A later shock within 24 hours of an event's shock hour is not a new event.
- **Universe at h.** The coins of the `data/lab` panel for that period other than BTC, with a bar at h and at every hour of the hold,
  and at least 30 days of bars before h. At least 8 coins, or the event is skipped and counted.
- **Rank.** Each coin's return over bar h (the shock hour). The idea's fixed cuts (above -0.5 %, below -5 %) are replaced, before any
  data is read, by thirds: long the top third, short the bottom third. Fixed cuts would make the legs' size depend on the event and
  often leave one empty.
- **Weights.** Within each leg, inverse 30-day volatility of hourly returns to the close of h, each leg at 0.5 of capital, so the
  book is dollar-neutral at 1x gross. Beta to BTC is reported, not hedged.
- **Entry and exit.** Entry at the close of bar h+1 (one full hour after the shock is known, as the idea's "T+1h"), exit at the close
  of h+13: 12 hours.
- **Costs.** Hyperliquid's: taker 4.5 bp plus 2 bp slippage on the ten largest by trailing volume and 6 bp otherwise, each side, on
  every leg (`hl_edge` constants). Funding: each coin's Binance settlements inside the hold from `data/funding_raw` (which starts 2023-01), charged as paid; before 2023 the day's sum in `data/universe`, pro-rated by hours held, the same way on every book and control.
- **One bar late.** Entry at the close of h+2 and exit at the close of h+14.

## Before any return is read

`python -m apex.shock_cross count` prints shock hours by period and the median universe size, reading BTC's bars and the coins'
presence only. **If development has fewer than 30 events the test stops** and records "too few". The count is written to
`reports/shock_cross_count.txt` first.

A build check comes before that: `data/lab`'s writer and bar label are not established (GROUND_TRUTH s8). For one coin and one month
the lab bars must match Binance's archive 1-hour klines as open-labelled bars, close to close within 1e-9, or the run refuses.

## The controls

1. **Random legs.** The same events, the same leg sizes, coins assigned to the long and short legs at random from that event's
   universe. 200 draws, seed 20261125, drawn from (seed, draw, event) alone.
2. **No shock.** The same rank-and-hold rule at hours where BTC's absolute hourly return is under 1 %, drawn at random from the same
   months, as many as there are events. 200 draws, same seed rule. This asks whether the ranking pays without the shock.

## The bar, on development (2020-01-01 to 2023-12-31, `data/lab/test`, 14 coins)

All of:
1. at least 30 events;
2. mean net per event above zero with t of 2 or more over events;
3. above control 1's mean plus 2 sd, and above control 2's mean;
4. above zero one bar late;
5. above zero at double cost;
6. maximum drawdown of the event book (1x gross per event, compounded in event order) under 10 %, and the block-bootstrap
   95th-percentile drawdown of its daily record, scaled to 10 % annual volatility, under 25 % (`PORTFOLIO_GATES`).

## The holdout (2024-01-01 to the end of `data/lab/y2026`, `data/lab/build` and `y2026`, opened once)

Opened only after development passed, by `python -m apex.shock_cross run --open-holdout`, which writes `shock_cross <time>` to
`reports/shock_cross_holdout_opened.txt` before reading it and refuses a second opening. Judged on conditions 2 to 6 with no minimum
count. **Which dates are clean:** `data/lab` was read by the strategy lab (clusters 224 to 228) and its 2026 runs for other rules; no
return after a BTC shock hour has been computed on any of it for this question.

## Deflated Sharpe

Computed at `REGISTRY_TRIALS` read at run time (302 at this writing; this draft adds one) with `hl_edge.FIRM_VAR_SR`, and recorded
with the count used. A book that trades a few dozen times a year will not reach the 0.90 gate; stated now, so a holdout pass earns
only paper.

## What a pass would and would not justify

- **A holdout pass** justifies a forward paper record on Hyperliquid's perps of the same coins, on the live hourly feed
  (`data/live_hl`), from the first shock after it is switched on, verdict at 20 forward events. It is also the only evidence that
  would justify asking whether it hedges `stack_core` on crash days; that is a further registration.
- **Nothing here** changes a live book or sends an order.
- **A fail** leaves C243 and C244 standing. No other threshold, rank cut, hold, entry delay or sign is tried.

## Weak points known now

- **The mechanism is a story.** After the shock hour, nobody named is forced to trade; the rule bets that leverage still to be
  cleared is in the coins that broke.
- **Few, clustered events.** Shock hours bunch in crash weeks (one event per 24 hours limits overlap, not dependence), so t is
  optimistic.
- **Different coin lists by period** (14 coins to 2023, 31 from 2024). The rule is the same; the universe is what the files hold,
  delisted coins absent, which favours the long leg.
- **Binance bars, Hyperliquid costs.** Prices are Binance's; slippage in a crash hour is likely above the flat assumption, which the
  double-cost check only partly covers.

## One cluster

One cluster, one trial. Trial count 302 at this writing (`apex/trials.py`); it goes up by one when merged.

## Data on the PC

- `data/lab/test`, `data/lab/build`, `data/lab/y2026` (Binance 1-hour bars; `strat_lab.load`), with the build check above.
- `data/hourly/hours/` BTCUSDT 1-hour closes (the shock).
- `data/funding_raw/` (settlement-level funding) and `data/universe/` (volume ranks for the slippage tier).

## Build notes (2026-11-21; clarifications and tightenings only, before any data was read)

Commands: `python -m apex.shock_cross count`, then `python -m apex.shock_cross run [--open-holdout]`.

- **The build check (clarification of "one coin and one month").** For each data/lab folder a period reads (development: `test`;
  holdout: `build` and `y2026`), BTC (else the folder's first coin) in the first calendar month the file covers whole, against Binance's
  archive 1-hour klines for BTCUSDT (fetched once on first run into `data/shock_cross/archive`, network). Pass: at least 90 % of the
  month's hours in both, and every common close within 1e-9 relative. The comparison with the lab shifted an hour is reported too, so a
  close-labelled file is named as such. A failure (or a failed download) refuses before anything is counted; on the holdout, before the
  opening is recorded.
- **Universe (tightening).** Bars at every hour h-1 to h+14: h-1 for the rank's return, h+14 so the one-bar-late check trades the same
  coins. "30 days of bars before h" is a first bar at or before h - 30 days. The 30-day volatility is the std of the 720 hourly log
  returns ending with bar h, with at least 480 of them; a coin without one is not in the universe.
- **Cooldown (clarification).** A shock h' with h' - h <= 24 h after the last event h is not an event; a return across a missing hour is
  no return.
- **Slippage tier (clarification).** "The ten largest by trailing volume" is `hl_edge.universe` (30-day mean quote volume) over every
  Binance perp in data/universe, on the last complete UTC day before the entry. A coin with no volume record pays the 6 bp tier.
- **Funding (clarification and tightening).** Per hour bar held (bars h+2 to h+13): inside the span `data/funding_raw` covers for the
  coin, its settlements in (entry, exit]; outside it, the day's sum in data/universe / 24. A leg with neither is charged nothing and
  counted; more than 2 % such legs in a period and the run refuses before any return. The repo's `perp_universe.fetch_all` defaults to
  2022-01, so data/universe may not cover 2020-21 on the PC; if so this refusal fires and the registration must name another source
  (for example `bayes_v2.funding`, which other lab studies use for 2020-23) before any return is read.
- **Control 1 (clarification).** Coins assigned by a permutation drawn from (seed, 1, draw, the event hour); leg sizes as the rule's
  (n // 3 each); weights inverse volatility, 0.5 a leg, as the rule.
- **Control 2 (tightening).** One hour per event per draw from the event's calendar month, drawn from (seed, 2, draw, the event hour):
  |BTC return| < 1 %, not within 24 h after any shock hour (a calm hour just after a crash is not "no shock"), and with a full universe
  (at least 8 coins). The control's figure is each draw's mean net per event.
- **Daily record (clarification).** Each event's hourly marks are booked on the UTC day of the bar they were earned in, half its cost on
  the first held bar's day and half on the exit bar's, funding on its bar's day. One constant scale to 10 % volatility, from development,
  is used for the holdout too.
- **Holdout data (clarification).** `data/lab/build` and `data/lab/y2026` joined per coin; the period ends at their last bar.
- **Count (clarification).** `count` prints both periods (the holdout from its folders' presence and BTC's bars only); `run` counts
  development only, before any return.
- **Beta (clarification).** Reported as the slope of the events' gross return on BTC's log return over the same hold.
- **Trial count.** `REGISTRY_TRIALS` is 308 at the build; the run reads it when it runs.

Trial count goes to 310.

### Results, 2026-11-21 06:21 UTC: `shock_cross` (141) and `futures_delist` (140)

- `shock_cross` amendment (before any return was read, after the count refused for missing 2020-21 funding): legs missing in
  funding_raw/universe take `bayes_v2.funding`; the units check passed (5,093 coin-days against funding_raw and 10,197 against
  universe, all within tolerance, ratio of sums 1.00).
- `shock_cross` (141): **FAILS development** (2020-01..2023-12, 142 events): mean net -0.47 % an event, t -5.51; a day late -0.51 %,
  double cost -0.67 %; random-legs control -0.20 %, no-shock control -0.18 %. The held-up-vs-broke spread ran the other way: after a
  BTC shock, the coins that broke outperformed the ones that held over the next 12 hours. The registration said "the opposite (buy the
  breakers) is not tried", so it is not run. The holdout (2024-01..2026-10, 29 events) stays unopened. Reopening the opposite is the
  owner's call, as a new registration that says why this line no longer applies.
- `futures_delist` (140): refused before any return was read: the notice-body parser could not read a delisting time in 96 % of the
  notices (25 event articles, 43 tickers; development 1 eligible event). The parser is being fitted to the real articles; the study counts
  as no result until it runs.

### Result, 2026-11-21 07:22 UTC: `futures_delist` (140) FAILS development

Amendments before any return was read (each dated in the draft's build notes): parsers fitted to the real notices; Binance's fundingRate
archive fetched for every bar month; events with no funding record anywhere for their whole hold dropped and listed (ICPUSDT and TLMUSDT,
both 2022-06-02; the archive has no 2022-06 file for either). Development 2022-03..2024-12: 31 events on 13 release days; mean net
-0.047 % an event (t -1.09), a day late -0.059 %, double cost -0.059 %; other-coins control -0.026 % (sd 0.026 %), same-coin-earlier
control -0.015 %. Shorting into Binance's compulsory close earns nothing net of cost. Holdout (21 events) stays unopened.

---

## 142. `funding_persistence` — Funding Information Ratio (FIR) Beta-Neutral Carry (Cluster 311, registered 2026-11-21 before any run)

- **Engine:** `apex/strategies/funding_persistence.py` (`FIRConfig(max_coin=0.05, tranches=7, beta_neutral=True)`), run via `apex/strategies/run_studies.py`.
- **Rule:** Same-day Binance funding `BF` (live parity via Hyperliquid `predictedFundings` `BinPerp`, verified live on 210 coins 2026-11-21) ranked by causal `FIR = (mean(BF_7d) / (std(BF_7d) + 5e-5)) * |mean(sign(BF_7d))|` on trailing 30d top-50 liquid coins (`>= $500k`), inverse 30d price-vol weighted, clipped at 5 % per coin, causally BTC-beta-neutralized (`max_btc_hedge=0.25`), net-capped (`|net| <= 0.25`, `|net_alts| <= 0.25`), 7-tranche weekday glide.
- **Costs:** 4.5 bp taker + 2/6 bp tiered slippage + Hyperliquid daily funding `F` (long pays positive) + 100 bp causal delist penalty.
- **Split:** Development `2024-02-01..2025-11-30` (exact `cap_study` dev period where Monday late carry failed); Holdout `2025-12-01..2026-09-30` locked behind `HoldoutGuard` (`reports/funding_persistence_holdout_opened.txt`), opened once ONLY if development passes all bars.
- **Control:** 50 deterministic cross-sectional funding-permutation draws (same prices, volume, costs, and portfolio construction).
- **Development bar:** net Sharpe >= 0.75, Newey-West lag-7 t >= 2.0, double-cost Sharpe > 0, 1-day-late Sharpe > 0, above control mean + 2 sd, max DD < 20 %. Holdout bar: Sharpe >= 0.50, double-cost > 0, 1-day-late > 0, max DD < 15 %, DSR reported at `REGISTRY_TRIALS`.
- **One cluster, one trial.**

## 143. `orthogonal_factors` — BTC/ETH-Orthogonal Residual Momentum + Idiosyncratic Low-Vol (Cluster 312, registered 2026-11-21 before any run)

- **Engine:** `apex/strategies/orthogonal_factors.py` (`OrthogonalConfig(max_coin=0.05, tranches=7, no_trade_band=0.0025, use_absorption_gate=True)`), run via `apex/strategies/run_studies.py`.
- **Rule:** Exact causal 2-factor rolling OLS residuals (`beta_window=60`, lagged beta) against BTC & ETH on `cap_study.load_history()` (with fixed `seam_scale` volume). 50/50 cross-sectional z-score of 28d Residual Momentum IR and 30d Idiosyncratic Low-Vol, inverse-vol weighted, 5 % coin cap, net-capped, 7-tranche glide, `absorption_ratio_gate`, `apply_no_trade_band(0.0025)`.
- **Costs:** 4.5 bp taker + 2/6 bp tiered slippage + Hyperliquid daily funding `F` + 100 bp causal delist penalty.
- **Split:** Development `2023-06-13..2025-06-30`; Holdout `2025-07-01..2026-09-30` locked behind `HoldoutGuard` (`reports/orthogonal_factors_holdout_opened.txt`), opened once ONLY if development passes all bars.
- **Control:** 50 deterministic cross-sectional weight-permutation draws.
- **Development bar:** net Sharpe >= 0.75, Newey-West lag-7 t >= 2.0, double-cost Sharpe > 0, 1-day-late Sharpe > 0, above control mean + 2 sd, max DD < 20 %. Holdout bar: Sharpe >= 0.50, double-cost > 0, 1-day-late > 0, max DD < 15 %.
- **One cluster, one trial.**

## 144. `core_netted_combo` — Risk-Parity Netted Blend of `funding_persistence` + `orthogonal_factors` (Cluster 313, registered 2026-11-21 before any run)

- **Engine:** `apex/strategies/portfolio_blender.py` (`BlendConfig(max_coin=0.05, max_gross=2.0, max_turnover=4.0, no_trade_band=0.0025)`), combining clusters 311 and 312 causally (`shift(1)` sleeve vol/corr risk parity) and netting coin weights before execution.
- **Split:** Development `2024-02-01..2025-11-30`; Holdout `2025-12-01..2026-09-30` locked behind `HoldoutGuard` (`reports/core_netted_combo_holdout_opened.txt`), opened once ONLY if development passes all bars.
- **Development bar:** net Sharpe >= 0.75, Newey-West lag-7 t >= 2.0, double-cost Sharpe > 0, 1-day-late Sharpe > 0, positive turnover reduction from cross-sleeve netting (`turnover_reduction_pct > 0`), max DD < 15 %, and Sharpe above the equal-weight average of its two standalone components.
- **One cluster, one trial.**

## 145. `carry_maker24` — 24-Hour Post-Only ALO Execution Alpha on Real Hyperliquid Tape (Cluster 314, registered 2026-11-21 before any run)

- **Engine:** `apex/strategies/carry_maker24.py` (`Maker24Config(horizon_s=86400, queue_frac=0.50, reprice_bp=15.0, max_reprices=24)`), evaluated on real recorded `data/hl/tape/{bbo,trades}` from `2026-11-05` onward across top carry rebalance coins (BTC, ETH, SOL, HYPE, XRP, DOGE, AAVE, AVAX, SUI, LINK) on both buy and sell sides ($10,000 parent order per coin-day window).
- **Pass bar:** mean `savings_bp > 1.5` bp per side vs immediate IOC taker benchmark with t >= 2.0 across coin-day windows, `maker_ratio >= 0.50`, and positive mean savings on BOTH buys and sells.
- **One cluster, one trial.**

Trial count goes to 314.

### Development results, 2026-11-21 08:45–08:46 UTC: `funding_persistence` (142), `orthogonal_factors` (143), `core_netted_combo` (144), `carry_maker24` (145) — all four FAIL registered dev bars; holdouts stay unopened

- **`funding_persistence` (142, cluster 311) FAILS development** (`2024-02-01..2025-11-30`, 669 days): net Sharpe `0.0805` (ann return `+1.02 %`, max DD `18.17 %`, NW lag-7 t `0.099`, DSR@314 `0.0003`, double-cost Sharpe `-0.3227`, 1d-late Sharpe `0.0359`, control `-0.4396 ± 0.5122`, ann turnover `53.77x`). Better than `cap_study` Monday carry at 5 % cap (`-0.99`), but fails the 0.75 Sharpe / double-cost / t >= 2.0 bars. **Holdout (`2025-12-01..2026-09-30`) stays unopened.**
- **`orthogonal_factors` (143, cluster 312) FAILS development** (`2023-06-13..2025-06-30`, 749 days): net Sharpe `0.3973` (ann return `+9.95 %`, max DD `31.77 %`, NW lag-7 t `0.591`, DSR@314 `0.0007`, double-cost Sharpe `0.2919`, 1d-late Sharpe `0.3692`, beats control `-0.5954 ± 0.3264` by `+3.04 sd`, ann turnover `26.77x`). Positive at double cost and 1d late, and beats its permutation control strongly, but misses the 0.75 Sharpe / 20 % DD / t >= 2.0 bars standalone. **Holdout (`2025-07-01..2026-09-30`) stays unopened.**
- **`core_netted_combo` (144, cluster 313) FAILS development** (`2024-02-01..2025-11-30`, 669 days): net Sharpe `0.7908` (ann return `+10.23 %`, max DD `16.07 %`, NW lag-7 t `1.095`, DSR@314 `0.0059`, double-cost Sharpe `0.5325`, 1d-late Sharpe `0.5849`, turnover reduction from cross-sleeve netting `25.46 %`). Clears the 0.75 Sharpe, double-cost, 1d-late, netting-reduction, and beat-component-average (`0.3901`) bars, but misses `max_dd < 15 %` (by 1.07 pp) and `newey_west_t >= 2.0` over the 1.83-year dev window. **Holdout (`2025-12-01..2026-09-30`) stays unopened.** Important finding: cross-sleeve netting + orthogonal factors turned the exact `2024-02..2025-11` carry-loss regime from `-12.6 %/yr` (`cap_study` 5 % cap) to `+10.23 %/yr` net (double-cost Sharpe `+0.53`).
- **`carry_maker24` (145, cluster 314) FAILS real-tape bar** (13 days, 258 coin-day windows across 10 coins × 2 sides on real `data/hl/tape/{bbo,trades}`): mean savings `-0.189 bp` (`t = -0.246`), **median savings `+5.149 bp`**, maker ratio `1.000`, mean passive IS `7.139 bp` vs taker IS `6.949 bp`, buy mean `-2.745 bp`, sell mean `+2.366 bp`. Fails `mean_savings_bp > 1.5`, `t >= 2.0`, and positive mean on both sides. **Microstructure lesson:** naive 15 bp reprice chasing on passive ALO orders saves `+5.15 bp` on the median window, but right-tail adverse selection / price runaways (especially on buys during fast rallies) wipe out the mean. Any future maker algorithm must cap chase distance or abort/cross early on adverse mid drift rather than blindly chasing 24 reprices.

---

## 146. `spot_perp_basis_resid` — Cross-Sectional Unclamped Perp-Spot Basis Residual (Cluster 315, registered 2026-11-21 before any run)

- **Engine:** `apex/strategies/spot_perp_basis.py` (`BasisResidConfig(basis_window=7, top_n=100, vol_floor_usd=5e5, max_coin=0.05, tranches=7)`), run via `apex/strategies/run_alpha_wave2.py`.
- **Mechanism:** Perp funding is clamped flat at `+0.01 %/8h` whenever basis sits inside `±5 bp`, erasing cross-sectional discrimination on 60–80 % of coin-days. Computing 7-day mean unclamped log basis `ln(P_perp / P_spot)` across overlapping `data/universe` ∩ `data/binance_spot` (474 coins, delisted included, causally scale-filtered `|median_30d| < 0.05`) and cross-sectionally residualizing against 7-day funding isolates pure spot-borrow-constraint and arbitrage-friction dislocation orthogonal to clamped carry.
- **Costs:** 4.5 bp taker + 2/6 bp tiered slippage + perp funding paid + 100 bp causal delist penalty.
- **Split:** Development `2022-03-01..2024-12-31`; locked holdout `2025-01-01..2026-09-30` (100 % unread for spot-perp basis), opened once via `HoldoutGuard` ONLY if development passes all bars.
- **Development bar:** net Sharpe >= 0.75, NW lag-7 t >= 2.0, 2x-cost > 0, 1d-late > 0, beats 50-draw permutation control by >= +2 sd, max DD < 20 %, `|corr(carry)| < 0.40`. Holdout bar: Sharpe >= 0.50, 2x-cost > 0, 1d-late > 0, max DD < 20 %.
- **One cluster, one trial.**

## 147. `xyz_clientele_tug` — Intraday-vs-Overnight Clientele Spread on `xyz:` Single-Stock Perps (Cluster 316, registered 2026-11-21 before any run)

- **Engine:** `apex/strategies/xyz_clientele_tug.py` (`ClienteleConfig(lookback=20, vol_floor_usd=5e7, max_coin=0.05, tranches=5, side_bp=10.0)`), run via `apex/strategies/run_alpha_wave2.py`.
- **Mechanism:** Lou, Polk & Skouras (2019, JFE) clientele segmentation on 70 `xyz:` single stocks (`data/events/stocks/*.parquet`, 2007–2026; `open` and `raw` columns never previously read in HL_EDGE 1–145). Strictly dividend-hygienic decomposition `r_id = ln(raw / open)`, `r_on = ln(close_t / close_{t-1}) - r_id`; long top third / short bottom third by trailing 20-session `sum(r_id - r_on)`, inverse-vol weighted, dollar-neutral + causal 60d SPY-beta-neutral, 5 % cap, 5-day staggered tranches.
- **Costs:** Primary bar uses full standard builder taker + slippage (`10.0 bp/side`) + symmetric `5.48 %/yr` funding; growth-mode (`3.0 bp/side`) and asymmetric conservative funding stress (`10 %/yr` long / `0 %` short) printed alongside.
- **Split:** Development `2007-01-03..2018-12-31` (12 years); locked holdout `2019-01-01..2026-09-30` (7.75 years, 100 % unread), opened once via `HoldoutGuard` ONLY if development passes all bars.
- **Development bar:** net Sharpe >= 0.75, NW lag-7 t >= 2.0, 2x-cost > 0, 1d-late > 0, beats 50-draw permutation control by >= +2 sd, max DD < 20 %. Holdout bar: Sharpe >= 0.50, 2x-cost > 0, 1d-late > 0, asymmetric 10 %/yr long-funding stress > 0, max DD < 20 %.
- **One cluster, one trial.**

## 148. `l1_qp_netted` — Transaction-Cost-Aware L1-Penalized Ledoit-Wolf QP (Cluster 317, registered 2026-11-21 before any run)

- **Engine:** `apex/strategies/l1_qp_optimizer.py` (`QPConfig(cov_window=90, beta_window=60, gamma=12.0, lambda_tc=2.5, max_coin=0.05, max_gross=1.0, max_beta=0.10)`), run via `apex/strategies/run_alpha_wave2.py`.
- **Mechanism:** Replaces naive diagonal `1/vol` + post-hoc clipping + scalar deadband with exact strictly-convex Garleanu-Pedersen / Boyd L1-cost-penalized Ledoit-Wolf QP over APEX's existing carry + trailing-dilution alpha on `data/universe` + `data/unlocks`, solved deterministically via FISTA against exact mainnet pilot constraints (`|w_i| <= 5 %`, dollar-neutral, BTC-beta band, per-coin cost tiers `6.5 / 10.5 bp`).
- **Baseline:** Exact equal-risk netted `carry + dilution` top/bottom-third book at identical 5 % cap, 7-tranche glide, and `net_band(0.0025)` (C190) on identical universe, dates, and costs.
- **Split:** Development `2022-03-01..2024-12-31`; holdout `2025-01-01..2026-09-30` (seen by carry/unlocks, so pass earns forward paper confirmation only), opened once via `HoldoutGuard` ONLY if development passes all bars.
- **Development bar:** QP Sharpe >= 1.50, Sharpe delta >= +0.15 over baseline, NW lag-7 t >= 2.0 on daily return differential, strictly lower max DD (< 15 %), strictly lower annual turnover, 2x-cost > 0, 1d-late > 0.
- **One cluster, one trial.**

Trial count goes to 317.

### Development results, 2026-11-21 09:22 UTC: `spot_perp_basis_resid` (146), `xyz_clientele_tug` (147), `l1_qp_netted` (148) — all three FAIL registered dev bars; holdouts stay unopened

- **`spot_perp_basis_resid` (146, cluster 315) FAILS development** (`2022-03-01..2024-12-31`, 1,037 days, 468 overlapping Binance spot+perp coins): net Sharpe `0.3083` (ann `+2.82 %`, max DD `11.89 %`, NW lag-7 t `0.485`, DSR@317 `0.0000`, double-cost Sharpe `-0.3955`, 1d-late Sharpe `+0.2487`, `corr_vs_carry = 0.294`, ann turnover `59.65x`). Beats 50-draw permutation control (`-0.8535 ± 0.5673`) by `+2.05 sd` and survives a 1-day lag, confirming a weak orthogonal gross basis signal, but 60x/yr taker turnover erases net edge at 1x–2x costs. **Holdout (`2025-01-01..2026-09-30`) stays unopened.**
- **`xyz_clientele_tug` (147, cluster 316) FAILS development** (`2007-01-03..2018-12-31`, 3,020 sessions, 63 `xyz` stocks): net Sharpe `-0.7514` at 10 bp standard builder cost (ann `-4.09 %`, max DD `42.07 %`, NW lag-7 t `-2.681`, DSR@317 `0.0000`, double-cost `-1.2380`, 1d-late `-0.6781`, growth-mode 3 bp `-0.4102`, asymmetric 10 %/yr long-funding stress `-1.4855`, control `-0.5337 ± 0.3073`, ann turnover `26.57x`). Going with 20-session `r_id - r_on` loses money across 12 years of US stocks; per strict discipline the opposite sign is not tried without a separate registration. **Holdout (`2019-01-01..2026-09-30`) stays unopened.**
- **`l1_qp_netted` (148, cluster 317) FAILS development** (`2022-03-01..2024-12-31`, 1,037 days): QP net Sharpe `-1.6074` (ann `-25.07 %`, max DD `60.17 %`, NW lag-7 t `-2.671`, double-cost `-1.7337`, 1d-late `-1.5049`, ann turnover `19.52x`) vs matched equal-risk netted baseline Sharpe `+0.3209` (ann `+4.89 %`, max DD `26.79 %`, ann turnover `37.56x`; Sharpe delta `-1.9283`, diff NW t `-3.201`). Although the L1 turnover penalty cut annual turnover by `48.03 %`, Markowitz covariance optimization under noisy daily crypto alphas systematically rotated away from volatile high-carry/dilution altcoins into low-vol pairs without carry edge (classic DeMiguel-Garlappi-Uppal estimation-error amplification). **Holdout (`2025-01-01..2026-09-30`) stays unopened.**

---

## 149. `carry_maker_bounded` — Bounded Passive ALO Execution with Hard Adverse-Drift Abort Cap on Real Hyperliquid Tape (Cluster 318, registered 2026-11-21 before any run)

- **Spec & Engine:** `docs/pending/strat_wave3_carry_maker_bounded.md`, `apex/strategies/carry_maker_bounded.py` (`BoundedMakerConfig(horizon_s=14400, queue_frac=0.50, reprice_bp=5.0, max_reprices=2, abort_drift_bp=15.0, maker_fee_bp=1.5, taker_fee_bp=4.5, taker_slip_bp=2.0, markout_s=300.0)`), run via `apex/strategies/run_alpha_wave3.py`.
- **Mechanism:** Fixes `carry_maker24` (145, cluster 314), which saved `+5.149 bp` median on real Hyperliquid tape but lost `-0.189 bp` mean due to unbounded 24x passive chasing into adverse right-tail sweeps. Posts strict post-only ALO at HL 5-sig-fig touch behind conservative 50 % queue-ahead on full 1-second BBO + deduplicated trade prints (`tid` replays dropped), allows at most 2 bounded `5.0 bp` passive step-ups, and enforces a **hard arrival-anchored adverse-drift abort cap at `15.0 bp`** (immediately cancelling passive order and sweeping remainder via IOC taker) with a 4-hour deadline fallback.
- **Sample:** ALL available real Hyperliquid tape days in `data/hl/tape/{bbo,trades}` with `>= 4` hours of BBO & trade files across the 10 carry coins (`BTC, ETH, SOL, HYPE, XRP, DOGE, AAVE, AVAX, SUI, LINK`) x 2 sides (`$10,000` parent order per window), compared directly against immediate IOC taker benchmark AND matched unbounded `carry_maker24` on the identical windows. Reports 5-minute post-fill adverse selection markout, maker fill ratio, abort rate, paired t-stat, and 2,000-draw day-clustered bootstrap 95 % CI.
- **Pass bar:** mean `savings_bp > 1.5` bp/side, window paired `t >= 2.0`, day-clustered bootstrap 95 % CI lower bound `> 0.0` bp, `mean_maker_ratio >= 0.60`, positive mean savings on BOTH buys and sells, and strictly improves both mean savings and worst-5 % tail shortfall (CVaR-5 %) vs matched unbounded `carry_maker24`.
- **One cluster, one trial.**

## 150. `funding_dispersion_carry` — Regime-Scaled Live-Observable Lagged Carry (Cluster 319, registered 2026-11-21 before any run)

- **Spec & Engine:** `docs/pending/strat_wave3_funding_dispersion_carry.md`, `apex/strategies/funding_dispersion_carry.py` (`DispersionCarryConfig(funding_window=7, live_funding_lag=1, top_n=50, vol_floor_usd=5e5, max_coin=0.05, tranches=7, no_trade_band=0.0025, spread_ema_span=14, y_floor_ann=0.06, y_full_ann=0.18, scale_deadband=0.15)`), run via `apex/strategies/run_alpha_wave3.py`.
- **Mechanism:** Live-observable 1-day-lagged Binance 7-day funding carry (`shift(1)`, matching `cap_study` 119) bleeds taker + slippage turnover when funding dispersion compresses near Binance's flat `+0.01 %/8h` floor. Computes strictly causal trailing annualized gross carry spread `Y_t = 182.5 * max(0, mean(top_third f7_obs) - mean(bottom_third f7_obs))`, smooths via 14-day causal EMA, ramps gross exposure smoothly across `[0.0, 1.0]` over `[6 %/yr, 18 %/yr]` (`~2x` to `6x` annual cost hurdle) with a `0.15` scalar hysteresis deadband and `0.25 %` per-coin no-trade band so the book steps cleanly to cash when carry does not clear costs.
- **Costs & Baseline:** 4.5 bp taker + 2/6 bp tiered slippage + actual daily funding `F` + 100 bp causal delist exit penalty on `data/universe` (900 Binance perps, delisted included). Compared head-to-head against identical unscaled live-observable lagged carry (`scale = 1.0`).
- **Split:** Development `2022-03-01..2024-12-31` (1,037 days); Holdout `2025-01-01..2026-09-30` (638 days) strictly sealed behind `HoldoutGuard` (`reports/funding_dispersion_carry_holdout_opened.txt`), opened NEVER unless every registered dev bar passes.
- **Controls:** 50-draw cross-sectional coin permutation control AND 50-draw random-timing circular-shift scaler control (same average exposure / time in cash).
- **Development bar:** net Sharpe >= 0.75, NW lag-7 t >= 2.0, double-cost Sharpe > 0, 1d-extra-late (`shift(2)`) Sharpe > 0, max DD < 15 %, strictly beats unscaled lagged carry Sharpe, cuts annual turnover by >= 15 %, beats cross-sectional permutation control by >= +2.0 sd, beats random-timing scaler control mean, DSR reported at `REGISTRY_TRIALS = 320`.
- **One cluster, one trial.**

## 151. `low_turnover_xs_vol_carry_blend` — Low-Turnover Lagged Carry + Slow Vol-Managed Trend/Breakout Netted Book (Cluster 320, registered 2026-11-21 before any run)

- **Spec & Engine:** `docs/pending/strat_wave3_low_turnover_xs_vol_carry_blend.md`, `apex/strategies/low_turnover_blend.py` (`LowTurnoverBlendConfig(top_n=50, vol_floor_usd=5e5, max_coin=0.05, max_gross=2.0, carry_funding_window=14, carry_live_lag=1, carry_glide_days=14, trend_fast_d=60, trend_slow_d=120, donchian_d=60, trend_xs_weight=0.50, trend_glide_days=14, target_vol_ann=0.08, spike_ratio_thresh=1.5, dd_start=0.05, dd_full=0.12, final_no_trade_band=0.004)`), run via `apex/strategies/run_alpha_wave3.py`.
- **Mechanism:** Resolves the exact bottlenecks of Wave 1 `core_netted_combo` (144: dev SR `0.7908`, 2x-cost `0.5325`, DD `16.07 %` vs `< 15 %`, high carry/mom turnover) by netting (a) slow 14d-smoothed live-observable (`shift(1)`) 14d-glide carry against (b) slow 60d/120d volatility-managed trend/Donchian breakout (50 % TS + 50 % XS, 14d glide) via strictly causal `t - 1` risk-parity sleeve weights, then applying strictly causal `t - 1` `8 %/yr` portfolio volatility targeting, `10d/180d` market vol-spike damping, and an iterative `t - 1` drawdown throttle (`5 % -> 12 %` DD) with mainnet pilot caps (`5 %` coin, `2.0x` gross) and a `0.40 %` netted no-trade band.
- **Costs:** 4.5 bp taker + 2/6 bp tiered slippage + actual daily funding `F` + 100 bp causal delist exit penalty on `data/universe` (900 Binance perps, delisted included).
- **Split:** Development `2022-03-01..2024-12-31` (1,037 days); Holdout `2025-01-01..2026-09-30` (638 days) strictly sealed behind `HoldoutGuard` (`reports/low_turnover_xs_vol_carry_blend_holdout_opened.txt`), opened NEVER unless every registered dev bar passes.
- **Controls:** 50-draw matched circular time-shift + cross-sectional permutation control (primary) AND 50-draw pure cross-sectional permutation control (secondary), plus 4-regime hostile stress destruction and purged/embargoed walk-forward splits.
- **Development bar:** net Sharpe >= 0.80, NW lag-7 t >= 2.0, max DD <= 15.0 %, annualized turnover < 20.0x/yr, double-cost Sharpe > 0.40, 1d-late Sharpe > 0.40, beats primary matched permutation control by >= +2.0 sd, positive cross-sleeve netting turnover reduction (`turnover_reduction_pct > 0`), DSR reported at `REGISTRY_TRIALS = 320`.
- **One cluster, one trial.**

Trial count goes to 320.

### Development results, 2026-11-21 13:29 UTC: `carry_maker_bounded` (149), `funding_dispersion_carry` (150), `low_turnover_xs_vol_carry_blend` (151) — all three FAIL registered dev bars; holdouts stay unopened

- **`carry_maker_bounded` (149, cluster 318) FAILS real-tape bar** (17 days `2026-11-05..2026-11-21`, 336 coin-day-side windows across 10 coins × 2 sides on full 1-second BBO + `tid`-deduplicated real `data/hl/tape/{bbo,trades}`): mean savings `-0.366 bp` (`sd = 8.754 bp`, `t = -0.766`), **median savings `+4.257 bp`**, day-clustered bootstrap 95 % CI `[-1.339, +0.537] bp` (`P(>0) = 23.4 %`), maker fill ratio `82.21 %`, abort rate `21.73 %`, timeout rate `0.0 %`, mean reprices `0.777`, mean exec time `161.31 s`, passive IS `7.303 bp` vs immediate taker IS `6.937 bp`, buy mean `-0.109 bp`, sell mean `-0.622 bp`, **5-minute post-fill adverse selection markout `-4.142 bp`**, worst-5 % tail savings (CVaR-5 %) `-22.834 bp`. **Matched paired comparison vs unbounded `carry_maker24` on the identical 336 windows:** bounded abort beats unbounded chasing (`mean -1.963 bp`, `t = -2.257`, `CVaR-5 % = -58.558 bp`) by **`+1.597 bp` (`paired t = +2.533`)** and cuts 5 % tail shortfall by `61.0 %`, confirming that bounding chase distance removes extreme sweep blowups. However, it still fails to beat immediate IOC taker on average (`-0.366 bp` vs `> +1.5 bp` bar) because unconditional resting quotes at the Hyperliquid touch suffer `-4.14 bp` 5-minute adverse selection and `21.7 %` 15 bp abort hits.
- **`funding_dispersion_carry` (150, cluster 319) FAILS development** (`2022-03-01..2024-12-31`, 1,037 days, 851 Binance perps including delisted): net Sharpe `-0.0381` (ann `-0.43 %`, CAGR `-1.06 %`, max DD `20.21 %`, NW lag-7 t `-0.068`, PSR `0.4744`, DSR@320 `0.0000`, double-cost Sharpe `-0.3159`, 1d-extra-late `shift(2)` Sharpe `+0.0320`, ann turnover `31.55x`, avg gross `0.6428`, mean scale `0.6965`, `1.83 %` of days in cash, median annualized spread `13.89 %`) vs matched unscaled live-observable lagged carry Sharpe `+0.2723` (ann `+4.13 %`, CAGR `+3.02 %`, max DD `29.57 %`, NW lag-7 t `0.447`, double-cost `-0.0056`, ann turnover `41.67x`; Sharpe delta `-0.3104`). Beats cross-sectional permutation control (`-0.6126 ± 0.5351`) by only `+1.07 sd` and **loses to the random-timing circular-shift scaler control (`+0.2247 ± 0.3078`)**. While the dispersion scaler reduced annual turnover by `24.29 %` and cut max DD by `9.35 pp`, scaling up into wide trailing funding dispersion anti-timed carry by loading full exposure right into peak crowded-leverage liquidation regimes. **Holdout (`2025-01-01..2026-09-30`) stays unopened.**
- **`low_turnover_xs_vol_carry_blend` (151, cluster 320) FAILS development** (`2022-03-01..2024-12-31`, 1,037 days, 851 Binance perps including delisted): net Sharpe `+0.2150` (ann `+1.43 %`, CAGR `+1.21 %`, **max DD `10.14 %`** [clears `<= 15 %`], NW lag-7 t `0.366`, PSR `0.6408`, DSR@320 `0.0000`, **ann turnover `7.31x/yr`** [clears `< 20x/yr`], pure apples-to-apples cross-sleeve netting reduction **`13.29 %`** vs `8.43x` unnetted, double-cost Sharpe `-0.0552` [fixed-weight double-cost `+0.1022`], 1d-late Sharpe `+0.4444`, avg gross `0.3338`, avg `|net|` `0.0480`, mean overlay scale `0.5613`, min DD throttle `0.2500`). Standalone sleeves had genuinely negative correlation (`-0.1340`) — `slow_carry` Sharpe `+0.2919` (DD `21.07 %`, turnover `23.68x`), `slow_vol_trend` Sharpe `+0.0686` (DD `31.30 %`, turnover `13.85x`) — and hostile 2022-crash stress DD stayed `11.16 %` (Sharpe `+0.0418`), with 4/7 purged 120d walk-forward folds positive (`[-1.515, -0.389, +1.663, +1.540, -0.890, +0.700, +1.785]`). However, it misses the net Sharpe `>= 0.80`, NW t `>= 2.0`, double-cost `> 0.40`, and matched control (`-0.1980 ± 0.5196`; pure XS control `-0.2975 ± 0.6253`) bars because standalone 14d lagged carry (`0.29`) and slow 60/120d altcoin trend (`0.07`) have weak gross edge over the 2022–2024 full Binance archive, and the `5 % -> 12 %` DD throttle dampened exposure after 2022 losses. **Holdout (`2025-01-01..2026-09-30`) stays unopened.**

## 152. `efficient_trend` (Cluster 321, registered 2026-11-23 before any real-data run)

20-bar signed net close-to-close move divided by the sum of absolute moves.
Long at efficiency >= 0.55, short at <= -0.55, otherwise flat. The thesis
is that large directional progress relative to path length filters chop.

## 153. `failed_breakout` (Cluster 322, registered 2026-11-23 before any real-data run)

Use the previous 20 highs and lows as a channel. Short when the current high
pierces the upper bound and the close returns strictly inside the channel.
Long on the mirror condition. Stay flat when both bounds are pierced or the
channel is flat. The thesis is that rejection of one extreme predicts reversal.

## 154. `compression_breakout` (Cluster 323, registered 2026-11-23 before any real-data run)

Before the signal bar, require the previous 5-bar high-low range to be at
most 35% of the previous 20-bar range, with a positive 20-bar range. Long
when the signal bar closes above the previous 5-bar high, short below the
previous 5-bar low, otherwise flat. The thesis is that a tight range followed
by a close outside it can identify directional expansion.

### Shared research contract for clusters 321–323

Use contiguous, open-labelled 1-hour UTC Hyperliquid perp OHLC from BTC, ETH
and SOL for the registered study. Prices are USD per unit. Signals are
dimensionless one-bar directional targets (-1, 0, +1) and zero is flat.
Decisions occur five seconds after close. A candle received after its own
decision deadline is excluded from all windows. Incomplete or missing
windows and flat denominators yield a flat signal. No same-close entry.

The development period is 2026-01-01 through 2026-08-31 UTC. Reserve
2026-09-01 through 2026-11-22 UTC for a sealed holdout. Use executable quotes
after the decision, charge observed fees and funding, simulate partial fills
against depth, and compare against a matched shuffled-label control. Check
a second run at double execution costs. Require positive net results on
development and the doubled-cost run, a positive majority of monthly
development folds, and a net Sharpe exceeding the 95th percentile of 200
matched controls before opening the holdout. Report deflated Sharpe using
the firm-wide trial count. Assumed arrival times are useful for exploratory
signal output and cannot qualify as evidence under this registration.
This change implements signal generation and synthetic checks. No real-data
development run or holdout has been performed.

Trial count goes to 323.

To generate the three offline signal columns for a single symbol:

```bash
python -m apex.strategies.price_action hourly.csv > targets.csv
```

The CSV needs `open_ts,open,high,low,close,arrival_ts`. Use ISO UTC
timestamps. An hourly parquet file with a datetime index also works. With
`--assume-on-time`, a file without arrival timestamps is accepted for
exploration. Provide closed hourly candles. The command prints targets
and has no venue connection.

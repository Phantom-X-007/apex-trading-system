"""Plain-language guide to every strategy and stack in the app: what it is, how it trades, why it should make money, and when it loses.

Read by data.strategies() and shown on the Strategies and Go live pages. Facts come from docs/HL_EDGE.md and the modules that run each book;
when a rule changes there, change it here. Nothing here affects trading.
"""
from __future__ import annotations

from typing import Dict, List, Optional

# ------------------------------------------------------------------------------------------------ the strategies in the live stack
G: Dict[str, dict] = {
    "binance_carry": {
        "plain": "Gets paid to hold positions that crowded traders pay for. It shorts the coins whose longs pay the most funding and buys the ones that pay the least, so the price moves mostly cancel and the funding is the profit.",
        "how": ["Every day it ranks about 100 liquid coins by their 7-day funding rate on Binance, the deepest market, so the ranking is hard to fake.",
                "Short the third paying the most, long the third paying the least, traded and funded on Hyperliquid.",
                "Each side is sized by inverse volatility, the book targets 10 % yearly volatility, and no coin may exceed 5 % of capital.",
                "The book is split into seven daily slices, so one day's ranking never moves everything at once. Binance data arrives a day late, so entries are one day behind by design."],
        "edge": "Traders who pile into longs with leverage pay funding every hour to keep them. Being on the other side of that crowd, hedged, collects it. It passed every test gate (Sharpe about 1.25 from 2024).",
        "risk": "A short squeeze on a crowded coin, or funding flipping across the market at once. Longs and shorts don't cancel perfectly, so sharp market-wide moves can hurt for a while."},
    "hype_carry": {
        "plain": "Owns HYPE and shorts the same amount of HYPE on the perpetual market. The two cancel on price, and the short collects HYPE's funding.",
        "how": ["Hold HYPE spot and short an equal amount of the HYPE perp.",
                "The pair is rebalanced as prices move so the hedge stays even, and the margin the short needs is charged in the scoring.",
                "HYPE is the one large coin that is both spot and perp on Hyperliquid with no bridge, so the hedge is clean."],
        "edge": "HYPE's perp usually trades with longs paying funding, so a hedged short is paid steadily with very little price risk. Very low swings on its own.",
        "risk": "Funding turning negative for a long stretch, or a fast HYPE rally that forces extra margin on the short. On the testnet the spot leg is simulated."},
    "hl_core": {
        "plain": "The foundation of every stack: half the Binance-ranked carry, half the HYPE hedge.",
        "how": ["Half of capital runs binance_carry, half runs hype_carry, each as described there.",
                "It is scored on its own each day so the stacks built on top of it can be compared with it."],
        "edge": "Two income streams that barely move together (correlation about 0.01), so the mix is steadier than either. It is the one book that passed every gate (cluster 51).",
        "risk": "The same as its two halves: squeezes on crowded coins and funding turning against carry across the market."},
    "core_turbo_30": {
        "plain": "The carry book with more leverage, cut back automatically as it loses. In the live stack it is the dial that decides how hard the carry leg is pushed.",
        "how": ["Scored on its own: hl_core with only the carry half run at 30 % volatility instead of 10 %.",
                "In stack_combo its record sets the carry leg's multiplier, between 1x and 3x. Each week it steps up 0.25 while this book beats hl_core in Sharpe with under 10 % drawdown, and down 0.25 otherwise.",
                "Every hour the multiplier is also cut in proportion to the stack's drawdown: at a 25 % drawdown it would be zero."],
        "edge": "If carry keeps working, more of it earns more. The rule only adds leverage while the levered version proves itself live.",
        "risk": "Leverage magnifies the bad weeks too. The weekly step and the drawdown throttle limit how fast that can happen, and real money stays inside the 2x gross cap."},
    "unlock_hl": {
        "plain": "Shorts coins that are about to have a large amount of new supply released (token unlocks), because early investors often sell when their tokens unlock.",
        "how": ["Token unlock schedules are published in advance. For each coin it measures how much new supply unlocks in the next 14 days.",
                "Short the coins with the biggest upcoming unlocks, long those with none, no coin above 5 % of capital.",
                "In the stacks it is added to the carry book coin by coin and netted, so a coin that both books want short is only counted once."],
        "edge": "New supply hitting the market tends to push the price down around the unlock, and the schedule is known ahead of time.",
        "risk": "A strong market rally lifts the shorted coins anyway, and an unlock that is already priced in pays nothing."},
    "weekend_fade": {
        "plain": "Bets that big weekend moves in stocks, indices and commodities partly reverse when the real markets reopen on Monday.",
        "how": ["Hyperliquid's builder markets (stocks, indices, gold, oil) trade 24/7 even though their home exchanges close at the weekend.",
                "If a market moves 1 % or more between Saturday 00:00 and Sunday 20:00 UTC, it takes the opposite side at Sunday 20:00 and closes at Monday 04:00 UTC, when the real prices are back.",
                "Only markets trading at least $1M a day; one times capital a weekend, split by inverse volatility; funding and double weekend slippage charged."],
        "edge": "With the home market shut, weekend prices are set by a thin crowd and overshoot. Holdout Sharpe 3.69, the strongest test result in the stack.",
        "risk": "Real news over the weekend that the Monday open confirms instead of reversing. It trades once a week, so its record builds slowly. On the testnet these legs are simulated: builder markets are mainnet only."},
    "ts_trend": {
        "plain": "Follows the trend on large coins: long what has been going up, short what has been going down.",
        "how": ["Each day, for each large coin, it averages the 20, 60 and 120-day returns, each divided by the coin's volatility.",
                "Long if that average is positive, short if negative, sized by inverse volatility.",
                "Also one of the three teams in the paper Fund."],
        "edge": "Crypto trends persist for weeks or months. Trend also tends to make money when carry has a bad crash, which is why it sits beside it.",
        "risk": "Choppy, sideways markets, where it keeps getting whipsawed. Weak alone (Sharpe 0.3 to 0.7), so it is kept small."},
    "xs_ml_net": {
        "plain": "A machine-learning model that ranks coins by how much a position in each would keep after funding and market moves. Long the best, short the worst.",
        "how": ["A model retrained step by step on past data only (walk-forward) predicts each coin's next-week rank of return after funding and after removing the market's move.",
                "Long the top third, short the bottom third, sized by inverse volatility and balanced so the book has no net market exposure, at 10 % volatility."],
        "edge": "It learns patterns across many coins that single rules miss, and it is taught exactly what the book earns, not just price.",
        "risk": "Models can stop working when markets change. Its holdout result was modest (0.64) and partly seen, so it is kept small and judged by its live record."},
    "macro_perp_book": {
        "plain": "A small book of traditional markets (stock indices, bonds, gold, currencies) on Hyperliquid's builder markets, for diversification.",
        "how": ["Thirteen macro markets that have a perp on Hyperliquid.",
                "Combines trend, cross-market momentum and risk premium signals, risk-balanced across the markets.",
                "On the testnet these legs are simulated, because builder markets are mainnet only."],
        "edge": "Macro markets move differently from crypto, so even a weak book can steady the whole.",
        "risk": "It failed alone in its backtest (Sharpe 0.62, and negative on recent dates). It is kept small and can be cut automatically by its own record."},
    "bayes_band": {
        "plain": "The owner's Bayesian Trend idea, rebuilt as a steady 4-hour trend book on 20 coins.",
        "how": ["Every 4 hours a Bayesian trend score is computed for each of 20 coins at three lookbacks (30, 60, 120 bars) and averaged.",
                "It always holds a view (long or short) and sizes each coin to a volatility target, re-sizing only when the side changes or the size drifts 25 %.",
                "Held at 12 % of equity in the stack."],
        "edge": "It is the one rule that held up in every test period (2020-23, 2024-25 and 2026). The volatility sizing is what made the difference.",
        "risk": "Trend reversals and choppy markets. It is a trend follower, so it gives back some gains each time a trend ends."},
    "chassis_robot_breakout": {
        "plain": "A breakout rule from the owner's trading robot, run with the same steady sizing as bayes_band.",
        "how": ["Goes long when a coin closes above its 20-bar high after not doing so on the previous bar, with volume 1.5x its average; the mirror for shorts.",
                "Runs on 4-hour bars across 20 coins. The position is held until the opposite signal (stop-and-reverse), sized to a volatility target.",
                "12 % of equity in the stack."],
        "edge": "Breakouts on high volume often start a move. Put on the trend chassis, it passed 2020-23 and 2026.",
        "risk": "False breakouts that reverse straight away, and quiet markets."},
    "chassis_refined_gold": {
        "plain": "The owner's 'refined gold' indicator combination, run on 20 coins with the same steady sizing as bayes_band.",
        "how": ["A score built from the Fast-trend and AI-gold-sense indicators, confirmed by a volume filter and an engulfing or momentum candle.",
                "4-hour bars, 20 coins, held until the opposite signal and sized to a volatility target.",
                "12 % of equity in the stack."],
        "edge": "On the trend chassis it passed both 2020-23 and 2026, where the original fixed-exit version had failed.",
        "risk": "Like any trend rule: choppy markets and sudden reversals."},
    "superatr_stop_1h": {
        "plain": "The owner's TradingView SuperATR strategy on gold (PAXG), slowed down and given a stop. In the stack at the owner's request.",
        "how": ["An ATR-based trend signal with momentum confirmation (threshold 1.618) on 1-hour gold bars.",
                "Takes profit in steps as the move extends, with a protective stop.",
                "12 % of equity."],
        "edge": "Gold trends cleanly at times, and SuperATR beat its random controls.",
        "risk": "It missed the pass bar in testing (cluster 214). It trades on the owner's instruction, not on proof, and the allocator cuts it if its live record falls 10 %."},
    "superatr_breadth": {
        "plain": "The same SuperATR rule spread over 10 crypto perps. In the stack at the owner's request.",
        "how": ["SuperATR signals on 10 perps, with the same stepped profit taking.", "12 % of equity."],
        "edge": "Passed on its first ten coins.",
        "risk": "Failed on 21 fresh coins, so the first result may have been luck. Kept small and cut automatically if it loses."},
    "lab_bayesian_trend": {
        "plain": "The original Bayesian Trend rule (ChartPrime) on 20 perps. In the stack at the owner's request.",
        "how": ["Long when the probability from four moving-average trends crosses above 0.5, short when it falls below.", "20 perps, each a twentieth of the leg; 12 % of equity."],
        "edge": "Trend-following on many coins; bayes_band is the version of the same idea that passed.",
        "risk": "It failed 2026 in testing. It trades on the owner's instruction and is cut automatically if its record falls 10 %."},
    "lab_super_volume": {
        "plain": "A SuperTrend-and-volume rule, waiting on the bench at zero size until its live record earns it a place.",
        "how": ["Trades the direction changes of a one-sided SuperTrend.", "Scored every day on paper; joins the stack at 12 % only after 28 days with Sharpe 1+, a gain and under 5 % drawdown."],
        "edge": "None proven yet: it failed 2026.", "risk": "Holds no money until it qualifies."},
    "lab_robot_momentum": {
        "plain": "The trading robot's momentum vote, waiting on the bench at zero size.",
        "how": ["Long when at least 3 of 5 momentum checks agree (RSI 30-70 and rising, MACD histogram positive and rising, close 1 % over the 20-bar average, volume 1.2x).",
                "Scored daily on paper; joins at 12 % only if its record qualifies."],
        "edge": "None proven yet: it failed 2026.", "risk": "Holds no money until it qualifies."},
    "lab_scalp_slayer": {
        "plain": "The owner's Scalp Slayer candle pattern, waiting on the bench at zero size.",
        "how": ["Three rising candles in a row, the last two bigger than the middle one, beyond the trend average and on a wide range.",
                "Stop at the recent swing low, target at the recent swing high. Scored daily on paper; joins only if its record qualifies."],
        "edge": "None proven yet: it failed 2026.", "risk": "Holds no money until it qualifies."},
    "lab_scalper_dd": {
        "plain": "A buy-the-dip scalper with a drawdown stop, waiting on the bench at zero size.",
        "how": ["Buys a close below the lower band in an uptrend (above VWAP and the 50-bar average) on a volume spike, and the mirror for shorts.",
                "Scored daily on paper; joins only if its record qualifies."],
        "edge": "None proven yet: it failed 2026.", "risk": "Holds no money until it qualifies."},
}

# ------------------------------------------------------------------------------------------------ scored on paper, outside the live stack
G.update({
    "xs_carry": {"plain": "The Fund's carry team: long the coins cheapest to hold, short the dearest, across about 30 large coins.",
                 "how": ["Ranks large coins by funding each week; long the lowest third, short the highest third, inverse-volatility sized."],
                 "edge": "Same idea as binance_carry on fewer, larger coins.", "risk": "Weak on its own; runs only in the paper Fund."},
    "xs_mom": {"plain": "The Fund's momentum team: long the recent winners, short the recent losers.",
               "how": ["Ranks large coins by recent return; long the top third, short the bottom third."],
               "edge": "Winners tend to keep winning for a while.", "risk": "Sharp reversals when the market turns. Weak alone; paper Fund only."},
    "twin_tight": {"plain": "The same asset listed twice on Hyperliquid (e.g. SK Hynix twice, KOSPI vs EWY): buy the cheap one, sell the dear one, wait for them to meet.",
                   "how": ["Watches the recorded order books of each twin pair.", "Enters with resting orders when the gap reaches 0.30 %, exits at 0.10 %."],
                   "edge": "Two prices for one thing must converge. First 11 days: 19 of 20 trades won.",
                   "risk": "Too few days to trust, and builder markets are mainnet only. Scored on paper."},
    "twin_tape": {"plain": "The twin pairs traded at a 1 % gap, paying the spread to get in.", "how": ["Enter at a 1 % gap crossing the real spread; exit when they meet."],
                  "edge": "Same convergence; 8 of 8 won so far.", "risk": "Too few trades to read. Paper only."},
    "twin_maker": {"plain": "The twin pairs at a 1 % gap using resting orders, so it earns the spread instead of paying it.", "how": ["Rest orders at the gap; exit when the prices meet."],
                   "edge": "Cheaper entry than twin_tape; 8 of 8 won so far.", "risk": "Orders may not fill. Too few trades to read. Paper only."},
    "outcome_taker": {"plain": "Buys mispriced contracts on Hyperliquid's prediction (outcome) markets against a fair value.",
                      "how": ["Estimates a fair probability for each outcome contract and takes the side when the market price is far enough away."],
                      "edge": "New markets are often mispriced.", "risk": "Scored on paper since 13 Nov 2026; too early to judge."},
    "core_turbo_20": {"plain": "hl_core with the carry half at 20 % volatility, cut as the book falls.", "how": ["Scored on paper beside core_turbo_30 to choose the right leverage."],
                      "edge": "More carry, more income.", "risk": "Larger swings; paper only."},
    "pm_core_10": {"plain": "The core book at 1x leverage with the cost of borrowing charged.", "how": ["Scored on paper to measure what leverage really costs."], "edge": "A realistic baseline.", "risk": "Paper only."},
    "pm_core_15": {"plain": "The core book at 1.5x leverage.", "how": ["Scored on paper to compare leverage levels."], "edge": "More of the same income.", "risk": "Bigger drawdowns. Paper only."},
    "pm_core_20": {"plain": "The core book at 2x leverage.", "how": ["Scored on paper to compare leverage levels."], "edge": "More of the same income.", "risk": "Bigger drawdowns. Paper only."},
    "multi_10": {"plain": "The core book plus the weekend fade at 10 % of capital.", "how": ["Scored on paper to size the fade beside carry."], "edge": "Two unrelated incomes.", "risk": "Paper only."},
    "multi_20": {"plain": "The core book plus the weekend fade at 20 % of capital.", "how": ["Scored on paper to size the fade beside carry."], "edge": "Two unrelated incomes.", "risk": "Paper only."},
    "multi_30": {"plain": "The core book plus the weekend fade at 30 % of capital.", "how": ["Scored on paper to size the fade beside carry."], "edge": "Two unrelated incomes.", "risk": "Paper only."},
    "floor_carry": {"plain": "Long spot, short perp on five coins: a simple hedged funding book.", "how": ["Holds each pair evenly hedged and collects the perp funding, with the margin model charged."],
                    "edge": "Funding income with little price risk.", "risk": "Thin income on few coins. Paper only."},
    "rotation_calm": {"plain": "Hedged carry across every pair that can be hedged, avoiding coins that just had a violent day.", "how": ["Rotates into the best-paying hedged pairs; refuses coins after a crash day."],
                      "edge": "Wider carry with a crash filter.", "risk": "Paper only."},
    "unlock_30_hl": {"plain": "The unlock short looking 30 days ahead instead of 14.", "how": ["Same as unlock_hl with a 30-day window."], "edge": "Catches larger, slower unlock selling.", "risk": "Paper only."},
    "weekend_nh": {"plain": "The weekend fade, skipping Mondays that are holidays on the home exchange.", "how": ["Same as weekend_fade, but no trade when Monday's market is closed."],
                   "edge": "Avoids weekends where nothing reopens on Monday.", "risk": "Paper only."},
    "night_fade": {"plain": "Fades moves made overnight while a market's home exchange is shut, Monday to Thursday.", "how": ["Bets against the overnight move into the next open."], "edge": "Tested: none.", "risk": "Failed its test. Paper only."},
    "overnight": {"plain": "Holds US index perps only overnight.", "how": ["Long the S&P and Nasdaq perps from 20:00 to 12:00 UTC on weeknights."], "edge": "Tested: none after costs.", "risk": "Failed its test. Paper only."},
    "xyz_carry": {"plain": "Funding carry across builder markets (stocks, indices, commodities).", "how": ["Long the cheapest funding, short the dearest, weekly."], "edge": "Tested: none.", "risk": "Failed (-3.06). Paper only."},
    "xyz_crowd": {"plain": "The opposite of xyz_carry: side with the crowd in builder markets.", "how": ["Long the dearest funding, short the cheapest."], "edge": "Looked good in development (2.68), then failed (-2.65).", "risk": "Failed. Paper only."},
    "twin_gap": {"plain": "The twin pairs on 4-hour bars with a high cost estimate.", "how": ["Enter on a 4-hour gap, exit when it closes."], "edge": "Failed on that cost model; rebuilt as twin_tight.", "risk": "Failed. Paper only."},
    "twin_gated": {"plain": "twin_gap, only when the gap pays three times the trading cost.", "how": ["As twin_gap with a cost filter."], "edge": "1.80 before costs, -0.20 after.", "risk": "Failed. Paper only."},
    "dex_gap": {"plain": "One asset on two builder exchanges: short the side paying more funding, long the other.", "how": ["Enter when the funding gap is 15 %/yr or more, exit under 5 %/yr."], "edge": "Tested: none.", "risk": "Failed. Paper only."},
    "lever_gap": {"plain": "Leveraged ETFs (SOXL, KORU) against three times their index.", "how": ["Trades the drift between them back to the line."], "edge": "The drift does not come back within a day.", "risk": "Failed. Paper only."},
    "lever_gated": {"plain": "lever_gap, only when the drift pays three times the cost.", "how": ["As lever_gap with a cost filter."], "edge": "None even before costs.", "risk": "Failed. Paper only."},
    "xa_pairs": {"plain": "15 related-market spreads (gold/silver, WTI/Brent, S&P/Nasdaq, EUR/JPY…) traded back to their usual relationship.", "how": ["Enter when a spread stretches, exit when it returns."], "edge": "Tested: none after costs.", "risk": "Failed. Paper only."},
    "xa_pairs_gated": {"plain": "The cross-asset spreads, only when the move pays three times the cost.", "how": ["As xa_pairs with a cost filter."], "edge": "Tested: none.", "risk": "Failed. Paper only."},
    "premium_fade": {"plain": "Fades a builder market's premium over its reference price while the home exchange is open.", "how": ["Sells the premium, buys the discount, while the real market sets the price."], "edge": "Tested: none.", "risk": "Failed. Paper only."},
    "lab_blend": {"plain": "The five lab trend rules blended into one book.", "how": ["Equal shares of the five lab rules."], "edge": "Tested: none in 2026.", "risk": "Failed. Paper only."},
})

# ------------------------------------------------------------------------------------------------ combined variants: the same parts, sized or netted differently
_V = {
    "full_stack": "The original combined book: carry, the HYPE hedge and the weekend fade together at full size. Passed its 10-month test at about 65 % a year.",
    "full_stack_7": "full_stack with the carry book split across all seven weekdays, so no single day's ranking moves it all.",
    "full_stack_w": "full_stack_7 with carry spread over 100 coins instead of 50.",
    "full_stack_c": "full_stack_w with no coin above 5 % of capital: the capped carry that real money must use.",
    "full_stack_c2": "full_stack_c with carry run at 20 % volatility, same per-coin cap.",
    "full_stack_u": "full_stack_c plus the 14-day unlock short.",
    "full_stack_u30": "full_stack_c plus the 30-day unlock short.",
    "full_stack_n": "Carry and unlocks netted into one set of positions, with the HYPE hedge and the fade. This netting is what the live stack uses.",
    "full_stack_m": "full_stack_n, moving risk out of carry as funding spreads shrink.",
    "full_stack_b": "The netted book using a blend of unlock signals fixed before its test.",
    "full_stack_90": "The netted book using a 90-day unlock signal, chosen after seeing results, so only its live record counts.",
    "full_stack_max": "Every sleeve summed: capped carry, HYPE hedge, fade, trend, ML and macro. The scored twin of stack_max.",
    "stack_guard": "full_stack with each sleeve cut in proportion to its own drawdown. Did no better than full_stack.",
    "multi_fade_25": "The core book with the weekend fade at 25 % of capital.",
    "multi_fade_50": "The core book with the weekend fade at 50 % of capital.",
    "multi_fade_100": "The core book with the weekend fade at 100 % of capital.",
    "pm_core_n": "Carry and the 30-day unlock book netted coin by coin at equal risk.",
    "pm_core_m": "Carry and unlocks netted, moving risk from carry to unlocks as carry's funding spread shrinks.",
    "pm_core_b": "The netted carry-and-unlock book with the blended unlock signal.",
    "pm_core_band": "pm_core_b trading less: it only re-sizes when a position drifts outside a band.",
    "pm_core_slow": "pm_core_b trading less: positions change slowly.",
    "pm_core_90": "The netted book with the 90-day unlock signal.",
}
for _k, _t in _V.items():
    G[_k] = {"plain": _t, "how": ["A variant of the combined book scored on paper every day: the same strategies with a different size, cap or netting.",
                                   "Variants run side by side so the best way of combining the parts is chosen on live evidence, not on a backtest."],
             "edge": "The parts' own edges (carry, unlocks, the weekend fade); the variant tests a better way of combining them.",
             "risk": "Paper only: no orders. Its parts already trade in the live stack at the sizes chosen so far.", "variant": True}

# ------------------------------------------------------------------------------------------------ stacks
S: Dict[str, dict] = {
    "stack_combo": {"plain": "The best combined stack: everything that has held up, plus the owner's picks, managed every day by the dynamic allocator. This is what the testnet account runs now and what real money will run.",
                    "how": ["18 strategies in five families: carry (binance_carry, hype_carry, the carry dial core_turbo_30), events (token unlocks, the weekend fade), trend (ts_trend, bayes_band, two chassis rules, the owner's picks, four lab rules on the bench), machine learning (xs_ml_net) and macro.",
                            "Each strategy proposes positions; they are added coin by coin into one book, so opposite views cancel and only the net is traded.",
                            "Shares are half fixed (stack_best's weights) and half set daily by stack_dyn's allocator from each strategy's own live record.",
                            "Cut: a strategy down 10 % from its peak, or that fails its verdict, goes to zero for 28 days. Tilt: after 28 days a better record earns up to 1.5x its share, a worse one down to 0.5x, by at most 0.25 a day. Admission: a bench strategy with 28 days, Sharpe 1+, a gain and under 5 % drawdown joins at 0.12.",
                            "The carry dial (1x to 3x) steps weekly on core_turbo_30's record and is cut every hour in proportion to the stack's drawdown.",
                            "Runs hourly. The book is checked every 5 minutes against its stops."],
                    "why": "Many income sources that don't move together, so the whole is steadier than any part, with the weakest parts cut by their own results instead of by opinion.",
                    "risk": "A day when carry, trend and events all lose together. On real money: the $5,000 cap, 2x leverage, 25 % per coin, the 10 % drawdown and 3 % daily-loss stops."},
    "stack_dyn": {"plain": "Every strategy with its share set each day purely by its own live record. stack_combo uses half of its shares.",
                  "how": ["Starting shares as in stack_combo; then cut, tilt and admission are applied every day from each strategy's forward record.", "The carry leg's leverage dial steps weekly on core_turbo_30 against hl_core."],
                  "why": "Lets the evidence decide the mix as it builds.", "risk": "Early on, records are short and noisy, so shares move on little evidence. Paper only."},
    "stack_best": {"plain": "stack_all plus the owner's three picks (superatr_stop_1h, superatr_breadth, lab_bayesian_trend) at fixed shares. stack_combo uses half of its shares.",
                   "how": ["The tested stack at fixed weights, plus the three picks at 12 % of equity each.", "The picks failed their own tests; they are in on the owner's instruction, and that is written on the stack."],
                   "why": "Gives the owner's strategies a live record beside the proven ones.", "risk": "The picks may dilute the tested parts. Paper only."},
    "stack_all": {"plain": "Every strategy that has held up, and nothing else: stack_max plus the two chassis trend rules. Kept on paper as the tested-only comparison.",
                  "how": ["stack_max unchanged, plus chassis_robot_breakout and chassis_refined_gold at 12 % each."],
                  "why": "Shows what evidence alone would have done, to compare with the stacks that include the owner's picks.", "risk": "Paper only."},
    "stack_max": {"plain": "The eight-part book: carry and unlocks netted, the HYPE hedge, the weekend fade, trend, ML, macro and bayes_band.",
                  "how": ["Capped carry netted with unlocks, the HYPE hedge and the fade at full size; trend, ML and macro at 1.0; bayes_band at 0.12.", "It ran on the testnet before stack_combo."],
                  "why": "The registered combined book that most of the rest is built from.", "risk": "Paper only now."},
    "stack_max_1k": {"plain": "stack_max squeezed onto the positions a $1,000 account can actually hold (Hyperliquid's $10 minimum order).",
                     "how": ["The same targets, keeping only legs large enough to trade at $1,000."], "why": "Shows what a small account loses by dropping tiny legs.", "risk": "Paper only."},
    "stack_core": {"plain": "The core with the carry at 3x and one trend sleeve: carry, the HYPE hedge, the weekend fade and bayes_band at 0.25.",
                   "how": ["Binance-ranked carry at 3x (cut by the drawdown rule and by the margin fit), the HYPE hedge, the weekend fade, bayes_band at 0.25."],
                   "why": "The owner's mainnet book (HL_EDGE 109): the parts that earned forward, each trend bet counted once.", "risk": "Testnet copy and the mainnet pilot."},
    "stack_lab": {"plain": "The three core books with carry capped at 5 % a coin, plus bayes_band.", "how": ["Carry, HYPE hedge and fade, plus bayes_band at 0.12."],
                  "why": "Tested how much trend to add beside carry.", "risk": "Paper only."},
    "stack_n": {"plain": "The three core books with carry and token unlocks netted against each other.", "how": ["Carry and unlocks added coin by coin, plus the HYPE hedge and the fade."],
                "why": "Tested the netting the live stack now uses.", "risk": "Paper only."},
    "stack_c": {"plain": "The three core books with carry spread over 100 coins and no coin above 5 %.", "how": ["Capped carry, HYPE hedge and fade."], "why": "Tested the per-coin cap real money needs.", "risk": "Paper only."},
    "stack": {"plain": "The first combined runner: carry, the HYPE hedge and the weekend fade at full size.", "how": ["full_stack traded as one book."], "why": "The starting point for every stack after it.", "risk": "Paper only."},
    "paper": {"plain": "hl_core on paper: the Binance-ranked carry and the HYPE hedge.", "how": ["Half carry, half HYPE hedge."], "why": "The base every stack is compared with.", "risk": "Paper only."},
    "fund": {"plain": "A $100,000 paper fund run like a real one: three teams (trend, carry, momentum), a CIO setting risk budgets and a risk officer, trading hourly.",
             "how": ["Each team proposes positions; the CIO gives each a risk budget by inverse volatility; the risk officer enforces limits; orders go out hourly on paper."],
             "why": "Tests whether a managed structure beats simply adding the strategies up (compare with the Crypto book).", "risk": "Paper only."},
    "crypto_book": {"plain": "The original $100,000 paper book of the same three teams, sized straight from the backtest with no CIO.",
                    "how": ["The three teams at their backtest weights, rebalanced on paper."], "why": "The plain comparison for the Fund.", "risk": "Paper only."},
}

ROLE = {"stack_combo": "live"}


def strategy(name: str, kind: str = "", tested: str = "", where: str = "") -> Optional[dict]:
    g = G.get(name)
    if not g:
        return None
    return {**g, "where": _where(where)}


def _where(where: str) -> str:
    return {"testnet": "Trading in the testnet stack now, and in what real money will run.", "fund": "Running in the paper Fund and Crypto book.",
            "forward": "Scored every day on paper. No orders.", "retired": "Tested and dropped. Nothing runs."}.get(where or "", "")


def stack(name: str) -> Optional[dict]:
    return S.get(name)


OVERVIEW: List[List[str]] = [
    ["Strategy", "One trading idea with its own rules, e.g. collect funding, or bet against weekend moves. Each is scored on its own every day, whether or not it trades."],
    ["Stack", "A bundle of strategies traded as one account. Their positions are added coin by coin, so opposite views cancel and only the net is traded."],
    ["The live stack", "stack_combo: what the testnet account runs now and what real money will run. Every other stack is on paper, for comparison."],
    ["Share", "How much of a strategy the stack holds. 1.00 is its normal size, 0.12 is 12 % of equity for the small trend rules, 0 means on the bench. The carry dial is shown as 1x to 3x."],
    ["Dynamic allocator", "Every day it cuts any strategy down 10 % from its peak (out for 28 days), tilts shares towards the better live records after 28 days, and admits bench strategies that earn it. On real money a new admission waits for your approval."],
    ["Forward record", "Results since the strategy started being scored live, after its backtest. One to three weeks says little; verdicts come at 12 or 26 weeks."],
    ["Paper", "Simulated with real prices and costs, no orders. Testnet is real orders with demo money. Mainnet is real money."],
]

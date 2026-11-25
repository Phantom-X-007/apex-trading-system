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
    "stack_omni": {"plain": "All-pillars combined max-profit Testnet & Paper runner: nets 3.0x carry+unlocks, all 13 stack_best sleeves, all 16 live-marked multi-strategy families (with self-tuning bandit weights), and Grand Main Real-PC HL tilts onto one account.",
                   "how": ["3.0x drawdown-throttled carry+unlocks + trend, ML, macro, bayes_band, chassis breakout/gold, superatr, and all 16 live-marked edge/alpha families summed coin by coin.",
                           "Self-tuning bandit scales winning families up (up to 1.4x) and throttles losing ones down (to 0.35x); unhedged cross-venue HL legs stay capped at 4%.",
                           "Runs live on Hyperliquid Testnet (demo money) with resting exchange stops, 80% margin cap, and 25% DD / 8% day stops. Excluded from Mainnet."],
                   "why": "Combines every active strategy, engine, and live signal family onto one netted account for maximum live-tested alpha discovery.",
                   "risk": "Higher combined gross exposure (up to 8x paper / 80% Testnet margin cap). Testnet & paper only — never enabled on Mainnet."},
    "stack_combo": {"plain": "The best combined stack: everything that has held up, plus the owner's picks, managed every day by the dynamic allocator. It is the dynamic-combined challenger, scored beside stack_core, which is the stack the testnet account and the mainnet configuration run now.",
                    "how": ["18 strategies in five families: carry (binance_carry, hype_carry, the carry dial core_turbo_30), events (token unlocks, the weekend fade), trend (ts_trend, bayes_band, two chassis rules, the owner's picks, four lab rules on the bench), machine learning (xs_ml_net) and macro.",
                            "Each strategy proposes positions; they are added coin by coin into one book, so opposite views cancel and only the net is traded.",
                            "Shares are half fixed (stack_best's weights) and half set daily by stack_dyn's allocator from each strategy's own live record.",
                            "Cut: a strategy down 10 % from its peak, or that fails its verdict, goes to zero for 28 days. Tilt: after 28 days a better record earns up to 1.5x its share, a worse one down to 0.5x, by at most 0.25 a day. Admission: a bench strategy with 28 days, Sharpe 1+, a gain and under 5 % drawdown joins at 0.12.",
                            "The carry dial (1x to 3x) steps weekly on core_turbo_30's record and is cut every hour in proportion to the stack's drawdown.",
                            "Runs hourly. The book is checked every 5 minutes against its stops."],
                    "why": "Many income sources that don't move together, so the whole is steadier than any part, with the weakest parts cut by their own results instead of by opinion.",
                    "risk": "A day when carry, trend and events all lose together. On real money: the $5,000 cap, 2x leverage, 5 % per coin, the 10 % drawdown and 3 % daily-loss stops."},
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

ROLE = {"stack_core": "live", "stack_combo": "challenger"}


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
    ["The live stack", "stack_core: the stack the testnet account runs now and the one the mainnet configuration is set to (carry at 3x, the HYPE hedge, the weekend fade and bayes_band). stack_combo is the dynamic-combined challenger scored beside it. Every other stack is on paper, for comparison."],
    ["Share", "How much of a strategy the stack holds. 1.00 is its normal size, 0.12 is 12 % of equity for the small trend rules, 0 means on the bench. The carry dial is shown as 1x to 3x."],
    ["Dynamic allocator", "Every day it cuts any strategy down 10 % from its peak (out for 28 days), tilts shares towards the better live records after 28 days, and admits bench strategies that earn it. On real money a new admission waits for your approval."],
    ["Forward record", "Results since the strategy started being scored live, after its backtest. One to three weeks says little; verdicts come at 12 or 26 weeks."],
    ["Paper", "Simulated with real prices and costs, no orders. Testnet is real orders with demo money. Mainnet is real money."],
]


# ------------------------------------------------------------------------------------------------ the new app (/v2): help for each page
# Written for the owner reading on a phone, not for a trader (2026-11-20): short sentences, the word a panel shows on screen, and for every
# colour that means trouble what to do about it. Each panel named here is one that static/v2/app.js draws; tests/test_app_v2.py checks that
# every section is present and that the panel names are in the script, so a renamed panel does not leave its help describing nothing.
# The page says where a number was read and when; "red" below means a red or amber pill, bar or line, or a red sentence.
# Nothing here changes what trades, and no step here asks for a control the new app does not have: where a fix lives in another tab
# it says so. Served as /api/guide.
V2_GUIDE: Dict[str, dict] = {
    "home": {
        "title": "Home",
        "answers": "Is the fund fine right now, and is anything waiting for me? Read the four big numbers first, then 'What needs you'. If that says nothing waits, you can close the app.",
        "money": "The switch at the top picks which money every page is about: Live is real money, Testnet is the exchange's practice account with demo money, Paper is a simulation at real prices. Check it before reading a number.",
        "panels": [
            ["Net asset value", "What the account is worth now: cash plus everything it holds, at today's prices. On Testnet it is the exchange's own figure."],
            ["Since the reset", "Profit or loss since the count began. A small line underneath gives the last 24 hours."],
            ["Drawdown", "How far the account is below its highest point, next to the fall at which the system stops itself. The bar fills as it gets close. Where it says 'rule', the limit is the system's rule and not a number the page could read."],
            ["Exposure", "How much is held, long plus short, as a multiple of the account. 1.00x means as much is held as the account is worth. L is long (gains when prices rise), S is short (gains when prices fall), net is the difference."],
            ["Profit and loss chart", "The same profit or loss drawn over time. The line turns red while the total is below zero."],
            ["What needs you", "The only list of things that are waiting for you. Each row opens the page where it is dealt with. Empty is good."],
            ["Venues", "One tile per exchange: whether it is trading, when its last pass ran, and for mainnet whether it is armed and how many go-live checks are green."],
            ["Paper books", "Simulated strategies running at real prices. They are for comparison and are not your money."],
            ["What happened", "The latest passes and the controls anyone pressed, newest first. An amber time means the pass had failures."],
            ["All accounts", "Every account at once, as the classic Overview showed it: the Fund, the Crypto book, the testnet account and the paper runners, each with its equity, today, drawdown, model margin and last pass, and their growth drawn together. Tap a row to open it."],
            ["Cockpit", "Visual intelligence command center: the 3-column Multi-Venue Constellation execution topology synchronized with the 4-layer Venue Connectivity Hub, 4-state Regime DNA ribbon, risk gauge dial, plain-English 5-second desk health brief, and workspace presets."],
            ["Every section", "One line per section with the question it answers. Tap one to go there."],
            ["Banner", "Says whether any real money is trading. Red means the mainnet pilot is armed."],
        ],
        "red": [
            ["The line under the title says 'N things to look at'", "Tap Show to read them, then open System. Most are a loop that stopped or a check that is late. The keepalive restarts a stopped loop within 15 minutes, so look again after that."],
            ["Drawdown bar amber or red", "Amber is 70 percent of the way to the limit, red is at the limit. At the limit the system flattens itself. Open Risk to see what is held. If you are worried, HALT stops new orders and asks you first."],
            ["'Not armed: nothing trades' on Live", "That is not a fault: real money is off until you arm it. You arm it on Treasury › Go live, once every check is green, by typing the arming phrase."],
            ["A figure says it could not be read", "The exchange did not answer. The page keeps the last copy and says it is a saved copy. If it stays like that, open System."],
        ],
    },
    "trade": {
        "title": "Trade",
        "answers": "What do we hold right now, how is each position doing, and what filled lately? This page only shows. APEX trades by its own rules, so there is no order button and this app never sends an order.",
        "money": "Positions come from the money chosen at the top. Paper shows only the paper book picked beside the switch.",
        "panels": [
            ["Positions, Long, Short", "How many positions, and the value held on each side. Net is long minus short."],
            ["Last pass or Open P&L", "On Testnet: how the last hourly pass went and how many legs are on the account against carried on paper. Otherwise: profit or loss on positions not yet closed."],
            ["Open positions", "One row per position. Entry is the average price paid, Mark is the price now, P&L is gain or loss if closed at the mark. Funding paid is the hourly payment between longs and shorts: positive means we paid, negative means we received. Liq. distance is how far the price must move against us before the exchange would close the position by force."],
            ["Stop", "The protective order resting on the exchange for that position and how far the price is from it. It works even when this PC is off. This column only appears when stops are on or some are resting."],
            ["Where the P&L came from or Closed positions", "On Testnet, profit split into what is real on the account and what is simulated beside it. Otherwise the last closed positions."],
            ["Recent fills", "Orders that were filled: time, coin, side, size, price and the fee. Realised is the profit or loss that fill locked in."],
            ["How orders filled", "Fees in basis points (100 bp is 1 percent), the share of orders that took the market price instead of waiting, and slippage: how far fills were from the price when the order was sent."],
            ["Performance", "The trading desk's own reading of the account: equity, profit in the period you pick (since the reset, 24 hours, 7 days, all time), margin, leverage and win rate, the profit chart against Bitcoin, what earned and what cost, the position map (each box is a position, its size the box's size, its colour its profit), profit by coin, exposure, activity by hour, and one card per strategy in the running stack. On Testnet, Full stack adds the legs the account carries in simulation; Account only shows the real fills alone."],
            ["Closed trades", "Every closed position with filters (wins, losses, newest, best, worst, a coin), and the accounting downloads (closed positions, every fill, funding payments) as files for Excel."],
            ["Testnet account", "The practice account's own page with all its controls: Gear (how many times the runner's size, Set at once or Glide one step an hour), Force one pass, Restart, Reset the count, Lower leverage, which runner it follows (Switch asks you to type a phrase), and Clear refusal. It also shows why the testnet differs from paper, which legs are on the account and which are carried, and its logs."],
            ["Model books", "Every stack as a simulated $10,000 book, best to worst, with its closed positions, and every strategy ranked by its daily record. Simulations only."],
        ],
        "red": [
            ["A 'none' pill in the Stop column", "That position has no protective stop on the exchange. Open Risk, Protection when the machine is off, to see whether stops are switched off or one failed to place. Turning stops on is the owner's switch outside this app."],
            ["Small Liq. distance", "The price is close to where the exchange would close the position. Open Risk, Liquidation distance. If it worries you, HALT stops new orders; FLATTEN closes everything and asks you to type a phrase."],
            ["Red P&L on a position", "Normal on a single position: the strategies hedge across positions, so judge the total on Home, not one row."],
            ["'could not be read'", "The exchange did not answer. Nothing was lost; check System."],
            ["'This tab is always the testnet account'", "The Testnet account tab ignores the money switch: it is the practice account whatever the switch says. Nothing is wrong."],
        ],
    },
    "markets": {
        "title": "Markets",
        "answers": "What is the market doing that matters to what we hold? It shows only what APEX itself reads. Top movers across the whole market are not available yet.",
        "money": "The price charts are public prices and do not change with the money switch. Funding and the movers list follow it.",
        "panels": [
            ["Bitcoin", "Bitcoin's price since the count began, as a yardstick: is the fund moving with the market or on its own?"],
            ["Funding on what we hold", "Funding is the hourly payment between longs and shorts. Positive means we paid, negative means we were paid."],
            ["What moved our book", "The coins that made or lost the most since the reset: closed profit, still-open profit and the total."],
            ["Testnet against mainnet prices", "Testnet only. How far the practice exchange's price is from the real one, and why some legs are carried on paper instead of on the account."],
            ["Shock feed", "Sudden moves that the recorder noticed in the last 48 hours, and the coins linked to them. Tap a coin to open its price page."],
            ["Options", "Arbitrage-free Gatheral SVI BTC 30D and 90D implied volatility surface with BSM Greeks, causal 25-delta skew arbitrage telemetry, and funding-financed OTM put crash insurance (-10% to -50% shocks, $0 principal borrowed). Paper shadow model only; Deribit and OKX fee schedules are unverified."],
            ["Memes, Outcome markets", "Tabs for things that are planned or only partly running. A box that says 'Not connected yet' means nothing is read and nothing runs."],
        ],
        "red": [
            ["A big gap between testnet and mainnet prices", "Testnet fills on that coin are not a fair test of real trading. It is why that leg is carried on paper. Nothing to do."],
            ["Price history unavailable", "The public price service did not answer. Try again in a minute; it does not affect trading."],
            ["A recent shock on a coin we hold", "Look at that coin on Trade and its liquidation distance on Risk. The strategies react by their own rules, so this is for your information."],
            ["An outcome-market loop shown as stopped", "Open System and read the loop's note. It is restarted by the keepalive within 15 minutes."],
        ],
    },
    "strategies": {
        "title": "Strategies",
        "answers": "What earns, and how far has each idea got? Ideas move along a line: idea, registered, paper, testnet, live. Nothing is trusted with real money until its record is long enough.",
        "money": "This page does not change with the money switch: it describes the strategies themselves.",
        "panels": [
            ["Prime stack and arsenal", "Unified old-plus-new showcase combining the proven testnet/paper core with the 12-sleeve APEX Prime v3 All-Weather Super-Stack, Wave 15 12-Pillar Total-System ($200k 5-profile) & Wave 16 Systemic Scale Guardrails, 10-pillar institutional benchmark certification (radar and Almgren-Chriss $100k to $250M capacity curves), and a searchable 95-engine institutional inventory (Waves 1-16) with click-to-inspect math dossiers and live on-disk verification."],
            ["Predictions and performance", "Live on-disk forward desk and AI prediction engines (LLM Desk, Forward Desk, Whale Exit, XYZ ORB, Twin Exec, Outcome Taker, Kronos, Exec Meter and Tape Lab) paired with the $200k 4-Tier Real-Data Multi-Vol Paper Marathon ledger, multi-stack SVG equity and drawdown curves, 12-sleeve correlation matrix, and filterable causal forecasts."],
            ["On the testnet, On paper, Live", "How many strategies are at each stage. Live is the count in the stack real money would run, and says 'not armed' while the mainnet pilot is off."],
            ["Trial count", "Every test ever run, counted. The more tests, the more likely one looks good by luck, so this number raises the bar a new result must clear."],
            ["Pipeline", "One row per strategy. Tested is how it did on history it had not seen. Forward return is its record since it started paper trading at real prices. Weeks is how long that is: under three weeks says little. Verdict is the final call. Tap a row to read its record."],
            ["Stage buttons", "Filter the list. Ideas are hypotheses that have not been tested yet; they are not strategies."],
            ["Combined books (stacks)", "Several strategies traded as one account. Parts shows how many passed their tests."],
            ["Research lab", "Studies run, the registry, and signals being scored against the bar they must clear. 't' is how many standard errors from zero a result is; it has to beat the bar."],
            ["Copy trading", "Planned. Nothing is read yet; it lists the rules a source must pass first."],
            ["Stacks and shares", "Every strategy, stack by stack, with its share today and the In / Out switch of the dynamic stack, the admission mode (auto or you confirm), what changed today, the best forward records, the newest signals and the retired ones. Switching asks you to type a phrase."],
            ["Runners", "Every paper runner and the testnet copy, with equity, today, drawdown and margin. Tap one for its page: its positions, passes, order tickets, and its own HALT and FLATTEN."],
            ["Forward tests", "Every forward experiment, recorder and scorer as the status check reads them. A result counts only at its registered date."],
            ["Paper scoring", "Forward paper books scored daily, as a table or as small charts, and the estate's shadow rules."],
            ["Stat arb", "Spread trades between related markets, on paper only: what the tests found, each book, today's spreads and what is held. Score now runs the scoring."],
            ["Fund and crypto book", "The two original paper books with their controls: Pause, Size multiplier, Circuit breaker, take a strategy out or put it back, disable a market, Flatten. Each control is carried out at the book's next hourly cycle."],
            ["Research and registry", "Every part of the estate with its status and evidence (filter and search), the cluster verdicts, the studies, the tamper-evident ledger and its online check, and the track record pack for investors."],
            ["Simulation studio", "Offline interactive decision-support sandbox: What-If Capital & Leverage sliders, 7-Crisis historical stress replay lab, 6-Venue L2 smart router preview, and the 12-engine strategy catalog. Never sends orders or changes live limits."],
            ["Curve", "A small line of a strategy's own paper record, where one is scored. Green ends higher than it started, red lower."],
        ],
        "red": [
            ["A FAILED verdict or a 'failed' tested pill", "That idea did not earn its place. It is dropped by the rules, not by you. If it is in a live stack, tell whoever runs the research."],
            ["COLLECTING", "Amber means it is still being watched. Wait: the verdict arrives at 12 or 26 weeks; a book that meets its bar on a record too short to tell luck from edge waits for the next look (26 or 52 weeks)."],
            ["'unverified' or 'not triaged'", "A detail not yet confirmed, or an idea no reviewer has scored yet. Nothing breaks."],
            ["A strategy in a live stack losing money", "Look at Risk first. Strategies lose in some weeks by design; the system's own limits act before you need to."],
        ],
    },
    "risk": {
        "title": "Risk",
        "answers": "What can hurt us, and what protects us if this PC goes off? This is the page to read when you feel uneasy. It also holds the two big buttons, HALT and FLATTEN.",
        "money": "Everything here is for the money chosen at the top. Paper books rest nothing on an exchange, so they have no stops or liquidation price.",
        "panels": [
            ["Limits", "Gauges against each limit. Drawdown is the fall from the highest point. Day loss is the loss over the last 24 hours. Gross exposure is how much is held against the account. Largest coin is the biggest single position. Model margin is how much margin the runner works out it is using. A bar turns amber at 70 percent of its limit and red at the limit. 'rule' marks a limit that is the system's rule rather than a number the page could read."],
            ["Liquidation distance", "For each position, how far the price must move before the exchange would close it by force. Smaller is closer."],
            ["Books that move together count once", "If two paper books rise and fall together, they are really one bet, and the pair is capped at its larger one."],
            ["5-minute limit watch", "Testnet only. A check between the hourly passes. It says when it last ran and why it cut anything back."],
            ["Exchange stop on every leg", "A protective order for each position, resting on the exchange, so it works while this PC is off. 'on' is good. The percentage is how far from the price it sits; it is wide on purpose so a normal day does not close single positions."],
            ["Stops sized by weight", "Live only. Off means every stop sits at the same distance. On means each stop sits closer for bigger positions, so that one position cannot lose more than the stated share of the account (never nearer than 10 percent from the price). It is shown for reading only: the owner changes it outside this app, and this app has no control for it."],
            ["PC clock against Hyperliquid's", "Orders carry a time that the exchange checks. A clock that is more than a few seconds out can make it refuse orders. Plus means this PC is ahead."],
            ["Stop everything", "On the real-money account HALT stops new orders and still allows reductions; on a testnet or paper runner HALT stops every order, and the runner's own drawdown and day-loss flattens still fire. FLATTEN closes every position and holds the book flat. Each asks you first, and FLATTEN asks you to type a phrase. Lift undoes it."],
            ["Exposure", "Leverage (everything held against the account), gross, net, margin used and the largest positions as a share of the account. Real money is capped at 2x and 5 percent in one coin."],
            ["Execution costs", "What trading really costs: the fee, how far fills land from the middle price (slippage), and how often orders took the price instead of waiting."],
            ["Liquidity", "Testnet only. Each position against the order book: how much of it could be closed in one order now. Below 100 percent means the book is thinner than the position."],
            ["War room", "Executive risk war room: 8-component PnL attribution waterfall, liquidation-cluster magnet bar, advisory AI multi-model council debate, Go-Live 10-Gate Mission Control board, and one-click AIMA Investor DDQ export."],
        ],
        "red": [
            ["A gauge bar at red", "A limit has been reached. The system cuts back or flattens by its own rules. Read Home's 'What happened' to see what it did; use HALT if you want no new orders while you look."],
            ["Exchange stops 'off' or 'off, N still resting'", "While this PC is off nothing closes a position. Turning stops on is the owner's switch outside this app. 'Not placed or not cancelled' lists the coins where the exchange refused one; it retries after an hour."],
            ["Clock pill amber or red", "The PC clock has drifted. Fix the clock (set the PC to sync its time) and check again after the next hourly run."],
            ["'In force now' shows HALT or FLATTEN", "A hold is on. That is deliberate. Press Lift when you are ready for trading to continue."],
            ["Near, in the liquidation table", "That coin is close to forced closing. Consider HALT, and read Trade for the size."],
            ["Closable now under 100 percent", "That market's book is thinner than the position. On the testnet this is common and is why some legs are carried on paper. Nothing to do unless it is on mainnet."],
        ],
    },
    "treasury": {
        "title": "Treasury",
        "answers": "Where is the money, and what is left to set up before more of it can work? This page records and reports. It moves no money: only you move money, by hand, outside this app.",
        "money": "Balances follow the money switch. The setup list and the venue profiles are the same for every money.",
        "panels": [
            ["Balances", "What each account holds. 'not connected' means no address is entered yet."],
            ["Other venues and wallets", "Venues that are not Hyperliquid, with their setup state: connected, demo, or not set up."],
            ["Hyperliquid mainnet: go live", "The checklist before real money trades. Green is done. 'you' means a step only you can do. 'automatic' means the system will do it. Red is not done. Arming happens on the Go live tab; keys trade but can never withdraw."],
            ["Capital rotation", "How the allocator spreads money across strategies. Testnet share is what it gives each now. Mainnet share is what real money is allowed, as you approved it."],
            ["Transfers and profit sweeps", "A record of money moved in and out. A record only."],
            ["Venues and accounts", "Each venue's fees, how its carry is paid, whether it is open now, and the order path: live means APEX can send orders there, none means no account is connected. 'unverified' means a detail still has to be confirmed in the account."],
            ["Your setup checklist", "Each account the fund needs, in the order to set them up, with how. It only reports whether an address is set; it never shows one. Keys go into the launcher, never into this app."],
            ["Exchange desk", "Planned: what Intafaced's clients hold against the house. Not connected, so no figure is shown."],
            ["Go live", "Everything for the real-money account: the readiness checklist, the account address, the API wallet's address and the capital cap (Save), Arm (type the arming phrase once every check is green), Disarm, Halt and Flatten, what the first pass would trade, the shares real money may hold with Approve, the live book, the hard shut-offs, mainnet's order books and the scaling plan. The exchange stops are shown here read only."],
            ["Portfolio", "Every account APEX runs or watches, and a what-if lab: pick strategies and see how they would combine (the money split, how they move together, the swings and a year replayed a thousand ways). It trades nothing. A plan can be saved as a draft."],
            ["Investors and licensing", "Verified forward track record, Bloomberg PORT metrics, calendar monthly heatmap, white-label theme switcher, printable LP tear sheet, and the self-contained AIMA Institutional Investor DDQ Data Room export."],
        ],
        "red": [
            ["A go-live item shows 'you' or red", "Read the small line under it: that is the step to do. Most steps are done on the Go live tab."],
            ["An account balance in red text", "The exchange could not be read for that address. Check the address on the Go live tab or try again later."],
            ["'N share increases wait for your approval'", "Approve or leave them on the Go live tab, under Shares. Each approval asks you to type a phrase. Cuts never wait for you."],
            ["A line of the ledger could not be read", "A record is damaged. It changes nothing in the account; tell whoever keeps the records."],
        ],
    },
    "terminal": {
        "title": "Pro Terminal",
        "answers": "What is the market doing right now on any coin, alongside our positions, fills, protective stops, and cross-venue funding spreads in one workspace?",
        "money": "The watchlist highlights coins held in the money chosen at the top; the chart overlays that account's own fills, entry price and resting exchange stop.",
        "panels": [
            ["Watchlist", "Coins currently held in the selected account plus top Hyperliquid leaders. Clicking any coin loads its interactive candlestick chart and live position detail immediately."],
            ["Pro Chart", "Interactive TradingView-style local canvas chart with candlesticks, volume histogram, crosshair OHLCV readout, scroll zoom, drag pan, and toggleable causal overlays (EMA 20, EMA 50, VWAP, Bollinger Bands, fills, and stop levels)."],
            ["Desk Telemetry", "Net asset value, 24-hour P&L, gross and net exposure, drawdown gauge, selected coin position summary, and the top cross-venue annualised funding spreads."],
            ["Institutional Blotter", "Switchable bottom pane showing open positions, recent fills, the cross-venue arbitrage matrix, and Intafaced market-maker module readiness."],
        ],
        "red": [
            ["Price history unavailable", "Hyperliquid mainnet public candles did not answer or the coin is testnet-only. Check internet access or try another symbol."],
            ["Single venue feed active", "Only one venue's funding feed is recorded on disk, so cross-venue spreads cannot be computed yet until Binance, Bybit or OKX feeds are connected."],
        ],
    },
    "system": {
        "title": "System",
        "answers": "Is everything running? This is the page for 'is the machinery fine', not 'is the money fine'.",
        "money": "This page is about the machine and does not change with the money switch.",
        "panels": [
            ["Loops", "How many of the always-running programs are up. Some are off by design (opt-in)."],
            ["Hourly run", "The hourly routine that records, scores and checks. It shows how many steps and when it last ran; errors in a row is a count to watch."],
            ["Status check", "The system's own health check. 'all clear' is good. Check again runs it now."],
            ["Machine", "Free disk space and memory on this PC."],
            ["Always running", "Each loop with its state. A stopped loop is restarted by the keepalive within 15 minutes."],
            ["Last hourly run", "Each step of the hourly run and its result."],
            ["Recorders and heartbeats", "Whether the market recorders wrote today and when each scheduled task last ran."],
            ["Jobs", "Tasks you can start by hand, such as a research run. Each asks you first. Run is the only button."],
            ["Logs, Control log, Docs", "Logs are the programs' own diaries, newest first. The Control log lists every control anyone pressed. Docs explain how APEX works."],
            ["Phones and alerts", "Owner only. Set up phone alerts (and send a test), the morning summary, the offline watchdog, phone access through your private Tailscale network, your own phone's link and view-only links for your team."],
            ["Guide", "How to read this app: what is real money, what each account is, how a trade happens, every control and where it is now, and every page's help in one place."],
            ["Stop the Control Center", "Only on this PC, for the owner: stops this app's server. Trading, loops and scheduled tasks carry on. Start it again with APEX Control Center.bat."],
            ["Session loops, in detail; Scheduled tasks; Hourly ticks; Child errors", "The classic Services page: each loop's process and memory, each Windows task's last result and next run, the hourly ticks and the 5-minute watch, and any tick step that crashed."],
        ],
        "red": [
            ["A loop 'stopped'", "Wait up to 15 minutes for the keepalive to restart it, then press Check again. If it is still stopped, open Logs and read the last lines of that loop's log to pass to whoever maintains the system."],
            ["Status check 'N to look at'", "Read each line. Press Check again after fixing. Lines about a late tick usually clear themselves on the next hour."],
            ["Hourly run with errors in a row", "Open Last hourly run to see which step fails, then Logs, fund_tick.log."],
            ["Low disk space", "Free some space on the PC; recorders and logs stop writing when it is full."],
            ["A job shows 'exit' and a number", "It did not finish cleanly. Tap its log link and read the end of it."],
        ],
    },
    "admin": {
        "title": "Super-Admin Console",
        "answers": "Who is licensed on APEX, what are active commercial MRR/ARR and seat counts, what are users doing right now, and is the tamper-evident audit chain intact? Strictly founder/owner-only (HTTP 403 locked to all licensees and viewers).",
        "money": "Commercial governance and multi-tenant telemetry do not depend on the money switch and never read external client trading keys or wallets.",
        "panels": [
            ["Control plane", "Owner-only multi-tenant command center with 6 executive KPI tiles (Active Tenants, Active Commercial MRR, Annualized ARR, Trial Pipeline, Active Seats, Security Anomalies), searchable licensee directory, click-to-inspect tenant drawer, live masked user telemetry, and SHA-256 audit chain."],
            ["Licensees", "Organization roster across Proprietary Desk, Exchange Partner, Hedge Fund, Family Office, Pro Trader, and 14-Day Trial tiers with seat caps, white-label theme presets, and entitled module matrices."],
            ["User tracking", "Real-time masked user activity feed using 16-hex SHA-256 token fingerprints (never raw tokens or PII) plus local Tailscale view-only team link counts."],
            ["Audit chain", "Cryptographic SHA-256 hash-chained governance ledger verifying monotonic sequence integrity and surfacing security anomalies."],
        ],
        "red": [
            ["Audit chain integrity warning", "A single-byte mismatch or sequence break was detected in the admin audit log. Inspect the flagged sequence before provisioning or altering any tenant."],
            ["Security anomaly alert", "Repeated unauthorized Super-Admin probe, seat-cap overflow, or revoked-token reuse was flagged. Review the masked session fingerprint and rotate links on System › Phones and alerts if needed."],
        ],
    },
}
V2_ORDER = ("home", "terminal", "trade", "markets", "strategies", "risk", "treasury", "system", "admin")
V2_KEYS: List[List[str]] = [
    ["g then h", "Home"], ["g then p", "Terminal"], ["g then t", "Trade"], ["g then m", "Markets"], ["g then s", "Strategies"], ["g then r", "Risk"],
    ["g then y", "Treasury"], ["g then x", "System"], ["g then a", "Admin (Owner Super-Admin Console)"], ["?", "Open help for this page"], ["Esc", "Close help, a drawer or a dialog"], ["Ctrl+K", "Search and jump"],
    ["Space", "Pause or resume the live prices (the LIVE dot turns blue while paused)"],
]


def v2_guide() -> dict:
    """What /api/guide serves: the seven sections in page order, the keyboard shortcuts, and the one-line reading rule."""
    return {"order": list(V2_ORDER), "sections": V2_GUIDE, "keys": V2_KEYS,
            "reading": "Every number says where it was read and how long ago. Grey is calm, amber is worth a look, red needs you. 'Not connected yet' means nothing is read and nothing runs."}

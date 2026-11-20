# Autopsy: new combinations of failed and working pieces, never tested (drafts, 2026-11-20; nothing built)

For the main agent to choose from. Each is one cluster and adds **one trial** if registered. Searched docs/HL_EDGE.md first for each
combination ("blacklist", "notice" with carry, "Upbit" with carry, "absorb" with trend, "momentum crash", "lockup", "IPO", "Lunar",
"Golden Week", "holiday" fades, "order timing", "statarb" with a band, "entry filter", "xyz" momentum): none appears as a test. Ordered by
how much a pass would add to what trades, and by how clean its dates are. Where a draft was chosen after seeing a near miss, it says so.

1. **`event_blacklist`: failed event shorts as a risk filter on the working carry book.** `warned_short` (204) and `leverage_cut` (207) failed
   only because a hedged short on any thin coin also earned on those days, and `upbit_listing` (197) survived on Binance's list (median coin
   lagged BTC by 6 to 11 % over 14 days) but had too few events here. Read together they say: on these days a long in that coin loses. Rule:
   `carry_cap` exactly (hl_plus.capped_book, seven weekdays, 5 % a coin) with its **long** legs suspended for 14 days after any of the three
   events on that coin (Binance monitoring tag or spot-delisting notice, leverage-cut notice, Upbit KRW listing), weight not given to
   others; shorts untouched. Control: suspend the same number of long legs for 14 days on the same days, chosen at random among the book's
   longs, 30 draws. Bar on `HL_DEV` (2023-06-13 to 2025-06-30): Sharpe above `carry_cap`'s 1.52 with return not lower, late and double cost
   positive, above the control's mean plus 2 sd. Holdout `HL_HOLD` once (seen by `carry_cap`, so a pass is weak and needs its forward run).
   One trial.

2. **`peak_skip`: a failed exit model as an entry filter.** `exit_learn`'s `exit_peak` (280) does see tops (out-of-sample AUC 0.61 to 0.62)
   but failed because closing and re-entering cost more than the give-back. Used the other way it costs nothing: at each rebalance a leg the
   sleeve would newly open is not opened when the model's top probability is in the top decile of its own training window; nothing held is
   closed. Sleeves `xs_carry`, `xs_mom`, `ts_trend` as in 277. Control: skip the same number of new entries at random (20 draws). Bar: 277's
   (daily difference mean above zero with t of 2 or more, Sharpe above the random-skip mean plus 2 sd, double cost difference positive) on
   2022-06-01 to 2024-12-31; holdout 2025-01-01 to 2026-09-30 once (never opened for 277 to 280). One trial.

3. **`absorb_gate`: a failed timing signal as a momentum-crash gate.** `absorb_low` (209) failed as a long-only timer, but absorption (the
   market as one trade) is the condition under which trend books crash on a rebound. Rule: `ts_trend` (broad.sleeves) with its **short** legs
   set to zero while absorption is above its own trailing 365-day 80th percentile and the 50 largest fell over the last 30 days, both known
   at the close. Control: the same number of gated days placed as random spells of the same lengths (100 draws). Bar on 2022-03-01 to
   2024-12-31: Sharpe above `ts_trend`'s with max drawdown smaller, late and double cost positive, above the control's 95th percentile.
   Holdout 2025-01-01 to 2026-09-30 once. Unlike 249 (variance) and 229 (on/off by rule form), this gates one side on correlation. One trial.

4. **`xyz_mom`: the inverse of `xyz_reversal` where it failed below its own control.** 111 lost -2.24 against a random control of -1.28,
   about one control spread worse than chance, and its registration did not rule out the opposite. Rule: `hl_angles.rev_weights` with the
   sign reversed (long the best five-day return, short the worst, 30 largest `xyz` stocks, seven weekdays, 10 % vol, 10 bp a side).
   111's development dates were read for the opposite sign, so they decide nothing here; the test is **111's never-opened holdout**,
   2026-06-01 to 2026-09-30, read once, then forward. Bar there: Sharpe above 0.75, late and double cost positive, above the random-signal
   control's mean plus 2 sd. Caution written now: `xyz_crowd` (66), the opposite of 64, swapped sign between periods, so a pass on four months
   is weak. One trial.

5. **`holiday_fade`: the working weekend fade moved to the longest closures.** `night_fade` (68) failed and the registry's reason was that
   weekends have longer closures and thinner books. The longest closures are Asian exchange holidays: Lunar New Year, Chuseok, Golden Week and
   the Korean, Japanese and Chinese national holidays, for the `NIGHT_LOCAL` names on `xyz`. Rule: `weekend_fade`'s arithmetic (move of 1 %
   or more from the last home close to four hours before the reopen, against it, out four hours after the reopen, inverse volatility, Sunday
   side's double slippage) on each holiday closure of two or more sessions, from a holiday table fixed in code before any price is read.
   Control: random side, 200 draws. Bar: 112's (mean above zero, t of 1.5 or more, late and double cost positive, control mean at or below
   zero) once 15 closures exist; the history is short, so it is judged forward from registration on the tape's real prices. One trial.

6. **`rebalance_clock`: a failed seasonality used only to time orders the stack sends anyway.** `hour_season` (241) found a late-US drift
   of 4 to 8 bp on BTC and ETH, under one round trip. As a timer it pays no extra cost: each day's net buys go at the hour with the lowest
   learned drift ahead inside the 6 hours after the decision, net sells at the highest. Learned on build (2024-25) only, after the funding
   fix above. Measured on 1-hour Binance bars as implementation shortfall against sending at the decision hour, on `stack_max`'s daily
   turnover by coin, for test (2020-23) and 2026. Control: a random hour in the same window (200 draws). Bar: a saving of at least 1 bp per
   dollar traded with t of 3 or more on test, and positive on 2026. Section 44's minute model waits 15 minutes on a model; this is a
   calendar rule over hours. A pass registers a paper runner beside the live one, nothing more. One trial.

7. **`statarb_band`: two cost cuts that each worked, on the signal that had a return before cost.** `pca_statarb` (76) made 1.21 before
   cost and lost it to 20,939 trades; trading it slowly (`statarb_slow`, 87) lifted it from 0.30 to exactly 0.75; the no-trade band
   (`net_band`, 190) passed on the netted book. Never combined. Rule: 87's glide (a quarter of the way each day) plus 190's band (a coin moves
   only when more than 0.25 % of capital from target, then all the way). Control: random-side statarb through the same glide and band (as
   87's). Neutral bar on 2022-03-01 to 2024-12-31, and it must beat 87's 0.75. Holdout 2025-01-01 to 2026-09-30 once (never opened). Chosen
   after seeing 87's near miss, written as such. One trial.

8. **`lockup_short`: the unlock effect moved to equities on `xyz`.** Supply growth is what predicts in crypto (149, 152, 167 to 175). The
   same event exists for stocks: the IPO lockup expiry, usually 180 days after listing, with a known date. Rule: short each `xyz` single
   stock whose lockup expires, from 5 sessions before to 5 after, hedged with `xyz:SP500` at its 60-day beta, at fixed risk per event, 10 bp
   a side, funding charged. Event dates from each IPO's stated lockup, fixed in a file before any price is read. Control: the same windows on
   random `xyz` stocks with no event. Bar: at least 10 events, mean event return net of cost above zero with t of 2 or more, above the
   control's mean plus 2 sd. Few recent IPOs trade on `xyz`, so it is judged forward as events arrive. One trial.

9. **`vol_band_matched`: cluster 249 at matched risk.** 249 raised Sharpe in all three periods and halved the longest drawdown, and failed
   only on max drawdown, -20.3 % against -19.6 %, because its scaler's mean is above 1 (see the amendments file, note 4). Rule: the same
   scaler divided by its own trailing 365-day mean (known through the day before), so the average exposure is unchanged. Bar: 249's six
   checks unchanged. All of 249's dates were read, and this draft exists because of a 0.7-point miss, so it is judged **forward only**, on
   `bayes_band`'s paper record from registration, at 26 weeks. One trial.

10. **`crowd_gate`: the shared positioning of large wallets as a gate on trend.** Cluster 39 found that the best, the worst and random large
    wallets were all right over seven months: the signal was their shared positioning, not skill. Rule: `bayes_band`'s BTC and ETH legs held
    only when the net position of all eligible large wallets (39's 373, positions rebuilt as `hl_wallets.positions`, an hour late) agrees in
    sign; otherwise flat. Different from `copy_book` (284, mirrors vetted wallets) and `whale_exit` (281, exits on the best wallets leaving).
    Control: the same share of days gated at random spells. Bar: Sharpe above the ungated legs' with drawdown no larger, above the control's
    95th percentile. The fills exist only from 2026-04, so it is judged forward from registration, at 12 weeks. One trial.

Not drafted, and why: the opposite of `depth_skew` (206), `taker_fade` (183) and every section 30 to 34 rule (each registration ruled its
opposite out before running); spread momentum on `xa_pairs` (254, ruled out on those dates); a DST-aware `overnight` (63 lost at -0.55
against 0.99 simply held); any further unlock horizon (section 26: "the unlock family is now mapped").

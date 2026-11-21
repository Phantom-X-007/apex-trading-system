# Risk committee: `stack_core`, testnet copy and mainnet pilot (2026-11-20)

The committee played a hostile market maker and a sceptical risk committee. It reviewed the book the owner chose on 2026-11-20 (HL_EDGE 108, 109 and the 06:00 amendment):

- **Testnet copy.** Carry at 5x behind the 25 % drawdown throttle, `bayes_band` at 0.25, the weekend fade and no hedge. It runs under stack_max's limits: 6x gross, 1.25 a coin, and flat at a 25 % drawdown or an 8 % day.
- **Mainnet pilot, $5k, unarmed.** Carry at 3x inside a 2x gross cap, at 5 % a coin. It goes flat at a 10 % drawdown or a 3 % day. Exchange stops are sized so that each position loses 0.5 % of the account (an owner decision still pending: `exch_stops` and `exch_stop_by_weight` are both off by default).

**Nothing was changed.** Everything below is a proposal for the owner.

The figures come from three places:

- **The repo's own records.** These carry an HL_EDGE or ESTATE_LEDGER reference.
- **Illustrative runs of `apex/stress_committee.py`.** These were run in the cloud on a book shaped like hl_core's record: 34 legs, inverse volatility, gross 0.35 on half of capital. They are marked *(illustrative)*.
- **The PC run.** `python -m apex.stress_committee run` reads the real targets and history. It writes `reports/stress_committee_<time>.json` and `.md`, and those replace the illustrative numbers. Until it has run, treat every *(illustrative)* figure as an order of magnitude only.

## 1. How the book dies

### What the code actually does under stress
These were read from `apex/live/*` and are not modelled guesses.

1. **The exchange stop is not a loss cap.** A stop is placed again whenever the mid has moved a quarter of its distance in either direction (`exch_stops.fresh` uses `abs`). So while the PC runs, a leg that grinds against the book has its stop moved away every 2.5 % (on a 10 % stop). "Sized to lose 0.5 % a position" holds only for a move that covers 10 % within one pass.
   - The simulator confirms it. On a 33 % grind in 2 % hours the stop never fires while the PC is up. With the PC off it fires and holds the loss to 0.5 % (`test_a_slow_grind_is_followed_by_the_stop_while_the_pc_runs`).
   - The protection is therefore best exactly when the PC is offline, and weakest in the slow bleed that carry books actually die of.
2. **A stop past its limit fills nothing.** The stop's limit is 10 % past the trigger (`TRIGGER_SLIPPAGE`). A gap beyond that, such as an outage reopen or an oracle jump, leaves the order unfilled and gone until the next pass. In the illustrative outage_crash, 13 of 18 pilot stops were unfilled.
3. **Every exit is an IOC within 0.5 % of the mid** (`desk.execution.MAX_SLIPPAGE`), reduce-only included. The 10 %/3 % flatten fills only what rests inside that band, and retries at each look.
   - A market maker who pulls quotes beyond 50 bp, or simply widens the spread past 1 %, makes the kill switch fill nothing.
   - At $5k this rarely binds in normal depth. In a reopen with a tenth of the depth it can, and the simulator reports what was left unclosed.
4. **The net caps do not cover the carry.** `NET_CRYPTO_CAP` and `NET_XYZ_CAP` (0.10) cut only the added sleeves and the fade. The carry is balanced in names, not in dollars or beta (its weights are inverse volatility).
   - HL_EDGE 29 measured a net dollar exposure averaging +0.08 that reached +0.32 at 1x. At 5x that is up to 1.6 of equity.
   - It also measured most of the price return on the long leg. `carry_decomposition` in the report shows where this book's money comes from.
5. **The margin fit is switched off.** With no hedge, `fit_margin` returns at once ("nothing is cut") and `held_margin_use` reads 0. The testnet book's only size bound is review's 6x gross and 1.25 a coin.
   - At 5x the record's median carry gross is about 3.5x, and its maximum about 6x (HL_EDGE 51: 0.69x median and 1.19x maximum on the sleeve, doubled, times 5).
   - The illustrative maintenance margin was 0.58 of equity, against 0.28 on the pilot.
6. **From flat, 5x is over the turnover limit.** `review` holds a whole pass whose turnover exceeds 6.0. Building the book from flat at 5x with the band and fade on top can exceed it (`cold_start_held` in the report). Any full re-entry after a flatten is then held, not traded, and the runner has to creep back in through drift.
7. **The fade's real size is the net cap.** One-sided weekend legs (69 % of the fade's book is sold after a rise, HL_EDGE 15) are cut by the 0.10 builder net cap. So the stack's fade is a 10 % net bet, not the stress-sized 0.267. A 25 % Monday gap against every leg cost 2.6 % *(illustrative)*, and isolated legs past 33 % are capped at their margin.

### Scenarios
The table shows loss as a share of the account; negative is a gain. It covers the testnet book and the pilot, with exchange stops off and on *(illustrative)*.

| Scenario | Testnet | Pilot | What acts | Why it is dangerous |
|---|---|---|---|---|
| Funding flips across the carry book, 0.03 %/h for 3 days | 6.6 % | 3.4 % | nothing on testnet; the 3 % day stop on the pilot | carry *is* funding |
| The same at 0.095 %/h, just under the funding stop | **15.5 %** | 3.3 % (day stop) | the funding stop never fires | 0.1 %/h is 876 % a year; at 5x a book can bleed about 5 % a day under every limit |
| Carry shorts squeeze +35 % in 12 h | **10.8 %** | 3.8 % | 8 % / 3 % day stops, late by the hour | crowded-long shorts are what the carry sells |
| Squeeze, then ADL closes the winning longs, then +20 % more | **11.8 %** | 5.8 % | day stops, the next pass re-hedges at stressed cost | ADL takes the hedge off at the worst moment |
| Alt crash -30 % while BTC +10 % | gain | about flat | | the sign depends on the day's book; the PC run decides |
| Exchange down 4 h during -12 % / -20 % | 2-3 % gain | 0.1 % | stops fill at the reopen gap, or not at all | 13 of 18 pilot stops unfilled |
| Largest leg marks 25 % against for an hour, then back | 6.3 % with stops on | 0.1 % | the stop sells the bad mark | a stop on mark price is a gift to whoever moves the oracle |
| PC offline 12 h | 1.9 % gain / none | 0.4 % / gain | nothing but exchange stops | the PC is the only kill switch while exchange stops are off |
| Monday gap 25 % against the fade | 2.6 % | 2.5 % | the net cap, isolated margin | capacity and survivorship (HL_EDGE 11, 15) |

**History** comes from the PC run, both as today's weights and as the book held then. The repo already shows the shape of it:

- **2022.** Carry on Binance's list made **Sharpe -1.46 and -15.5 % in 2022 at 10 % volatility** (HL_EDGE 23). At the testnet's 5x that is roughly -50 % to -75 % before the throttle. The throttle and the 25 % stop end it near -25 %. The pilot's 3x behind a 2x gross cap trips its 10 % stop.
- **The worst minute.** At minute closes the worst day was -5.20 % on 2024-03-05 at 1x. That trips the pilot's 3 % stop, and at 5x it trips the testnet's 8 % stop (HL_EDGE 29).
- **What the replay leaves out.** The wick replay did not model ADL on the 2025-10-10 night, and Binance's minutes are not this venue's book.

## 2. Statistical scepticism
All of these come from the repo's records. The PC run recomputes them at 292 trials.

- **Carry.** DSR 0.94 was computed at the old trial-Sharpe spread of 0.45. At the search's own 0.91 the carry family reads 0.00 (HL_EDGE 38), and hl_core about 0.89. The record is under two years on this venue and is one regime. It was -1.46 in 2022 and 0.09 in 2026 on Binance's list (HL_EDGE 23). A Sharpe that runs 2.24, 0.93, 0.09 by year is not stationary.
  - **Bug probe: on time against late.** On time scores 2.37 and one day late scores 2.73 (HL_EDGE 51). A signal that improves when stale is a slow premium, not timing. It also means a look-ahead or alignment error would not show up as a drop. The run prints the Sharpe at -1, +1 and +2 days.
- **bayes_band.** DSR 0.001 to 0.07 at 231 trials (ESTATE_LEDGER 232). It is a long-trend book: the short side's Sharpe is about 0, and it is weak with BTC below its 200-day line (236). Its longest drawdown was 497 days, 2025 was a losing year on fresh coins (238b), and its 60 days on Hyperliquid candles made -2.7 %. Cluster 230's grid of 18 is recorded, so the run measures PBO on it.
- **Weekend fade.** t 2.73 on 43 weekends is "about what the best of 63 trials could reach by luck" (HL_EDGE 62). It drops to t 0.96 on Binance (cluster 112, not replicated), night_fade failed (68), and halving the cost erases the development half. Without its best three weekends the total halves. The run measures PBO on a 5 x 4 grid (trigger and exit) reproduced from cluster 62's code; a test holds the grid equal to `weekend_fade` at the registered numbers.
- **The pick itself.** The mix was chosen from 66 forward records over 11 to 15 days. With no edge anywhere, the best of 66 shows an annual Sharpe of about **13.7 over 11 days** (`selection_luck`). +9.32 % in 15 days is inside luck. Section 109 says so itself.
- **Walk-forward of the three choices.** These were scored by log growth after the runner's own stops: the carry multiplier on hl_core's record and on Binance's 2020-26 list, the band weight, and the fade size.
  - The question is whether 5x, 0.25 and 0.267 are what an out-of-sample procedure would pick, and whether they beat 1x, 0 and 0 out of sample.
  - The 2022 fold is where leverage is decided. A multiplier picked on 2023-26 alone has never seen it.

## 3. The hostile case, part by part

- **Carry at 5x (testnet).** A 50 % volatility book built on a 1x edge whose own deflated evidence is about nil at the honest spread, never scored forward at 5x (registered levels 2x and 3x).
  - Its income is funding: the market maker's inventory cost, paid only while longs are crowded.
  - Its losses come from squeezes on exactly the names it shorts, from funding flips the funding stop is too loose to see, and from ADL removing the winning leg.
  - The net caps exempt it, and the margin fit is off.
- **Carry at 3x on the pilot.** Better bounded. The 2x gross cap and 5 % per coin make it about a 1.5x equal-dollar carry, which is not the recorded inverse-volatility book (cap_study, cluster 119, measures that gap).
  - The 3 % day stop trips on days the 1x book has already had (2024-03-05).
  - The 0.5 % per-position promise is not true while the PC runs (finding 1).
- **bayes_band at 0.25.** Too small to matter, too thin to trust. Its net is held under 0.10 by the cap, it is correlated with the carry up to 0.64 on 90 days, and its forward verdict is 2027-05-10.
- **Weekend fade.** A thin-book edge on survivor-only markets that a market maker can see coming: entries fixed at Sunday 20:00, legs on the smallest names. It is capped at 10 % net, so it cannot kill the book. It can bleed, and its measured cost (`fade_costs.jsonl`) has to be read beside it.
- **Operations.** One PC holds the account stops, the throttle, the funding stop, the fade exit and the re-hedge after ADL. Exchange stops are off by default on mainnet.

## 4. What would change the committee's mind

- 12 weeks of forward record for `core_turbo_30` and `stack_core` with Sharpe above 1, drawdown under 10 %, no day past -3 %, and costs measured from fills rather than assumed. Picking from 66 records over 15 days carries no weight.
- A PC run showing carry-multiplier walk-forward picks of 3x or more on the folds that include 2022, and a carry-family PBO under 0.2.
- `bayes_band` passing its registered 26-week verdict. The weekend fade's measured real cost staying under twice the assumed on at least 10 weekends, the small markets first.
- A signed testnet rehearsal of exchange stops through a real 10 % move, including one gap past the limit price.

## 5. Recommended guardrails (proposals for the owner; nothing changes live from here)

1. **Testnet carry back to 3x (a registered level) until `core_turbo_30` has 12 weeks.** Or keep 5x only as a labelled stress test, not the reference book.
2. **Cap the carry's net dollar and beta exposure,** for example |net| at most 0.25 and net alts at most 0.25 of equity. The cap would act on the carry itself, not only on the sleeves.
3. **Funding stop proportional to leverage:** 0.1 %/h divided by the carry multiplier, or a book-level funding drain stop at 1 % of equity a day.
4. **Exchange stops that do not chase.** Set them again only in the position's favour (a trailing stop), or keep a separate fixed hard stop at entry +/- 20 % that is never moved while the leg lasts. Then "0.5 % a position" becomes true.
5. **An exit band for the kill switch only.** A flatten whose IOC fills under half within 15 minutes would widen to 2 % and then 5 %, logged and alerted. This is a change to execution and needs its own review.
6. **Switch mainnet exchange stops on** after the testnet rehearsal, with fix 4 first. **Add the off-machine dead-man** (`deadman` in alerts.json) before arming.
7. **On mainnet, keep the builder switch off for the fade** until 10 measured weekends exist.
8. **Sizing to re-enter:** after a flatten, re-enter in steps under the turnover limit rather than waiting for drift.

## Wiring and data
The module is `apex/stress_committee.py`, with tests in `tests/test_stress_committee.py`. `apex/cap_study.py` gained an optional `limits` argument for the replay; its own tests still pass. The research job is set out in `docs/pending/committee_wiring.md`.

On the PC the run reads these files:

- hl_core_targets.json;
- the stack_core runner's last_run.json, fade_legs.json and risk.json;
- margin_modes.json;
- only the `builder` key of state/mainnet/config.json;
- data/hl and data/universe(_ohlcv);
- data/lab (build, y2026, test and fresh2020);
- the tape's last 6 hours of books;
- the forward records.

A missing source is named in the report and the rest still runs. The pilot's 5 % book is not replayed past cap_study.DEV_END while cap_study's holdout is locked.

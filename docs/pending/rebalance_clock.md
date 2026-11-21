## `rebalance_clock`: cluster 241's hour-of-day drift used only to time orders the stack sends anyway (one cluster; registered 2026-11-20 before any run)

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

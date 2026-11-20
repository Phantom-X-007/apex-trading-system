## `delist_peers`: what a delisting notice does to the delisted coin's sector peers (cluster 286 provisional, registered 2026-11-20 before any of it was run)

For the main agent to merge into docs/HL_EDGE.md and raise the trial count. Code: `apex/rule_events.py`, tests `tests/test_rule_events.py`. Written in the cloud, which has no data, so nothing has been run, and no event count or return has been seen. The cluster number is the next free one after 285 if no other registration takes it first.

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

**One cluster, two trials** (the sign is chosen on development). Trial count +2.

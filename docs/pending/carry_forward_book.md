# Pending registration: carry forward book (paper-shadow)

For the main agent to merge into `docs/HL_EDGE.md` (agents do not edit it). Owner approved building these two routes as paper-shadow on 2026-11-26.

**What it tests.** Whether the two best direction-neutral carry routes research D measured from this PC earn, forward and net of
realistic costs, what the snapshot suggested (research D 6: HYPE C&C about $31/day per $100k at 30-day funding; long Binance spot /
short HL perp about $22-28/day per $100k).

- `CC_HL`: long HL spot HYPE (and UBTC when it qualifies), short the HL perp, same quantity.
- `CC_BX`: long Binance spot `<COIN>USDT`, short the HL perp. Universe: research D's list (ZRO, MEGA, ETHFI, ZEC, PENDLE, STRK, LDO).

**Code.** `apex/fund/carry_forward_book.py` holds the math spec in its docstring, and every rule number in `PARAMS`. Its sha256 is in
each ledger line; the first live line carries `ba966120a8a3718e180ceb69ed089c769ae9b5c9371b819038bdd403aeea6efc`. The runner is
`scripts/run_carry_book.py --if-due` (hourly). Tests are in `tests/test_carry_book.py`. State lives in `state/paper/carry_book/`. It is
paper only: no keys, no orders, `LIVE_ORDER_CAPABLE = False`.

**Rule, fixed before any forward result.**
- Selection is causal: trailing 168 h and 720 h realized HL funding, both at least 5 %/yr and at most 60 %/yr. At least 70 % of the 7-day
  hours must be positive, coverage must be at least 95 %, and the 72 h mean must not be negative.
- The 45-day carry must cover the measured round-trip cost. The round trip counts taker fees, both spreads, and for `CC_BX` the
  USDCUSDT conversion and the transfers.
- Exit when the 72 h realized mean is below 0, or when the basis moves more than 150 bp from entry. After an exit, wait a 24 h
  cooldown before re-entering.
- Funding accrues from HL `fundingHistory` only, never from predicted funding.
- The USDC/USDT rate is applied to every Binance leg (research E).

**Bar (proposed).** The verdict uses liquidation NAV (net of the cost to close), never the mid NAV. It is read only at forward days
28, 56 and 112. At day 112 a sleeve passes if all of these hold:
- the annualised liquidation-NAV return is at least 4 %/yr, which clears HL USDC lending at 2.57 % plus a margin;
- the maximum drawdown on liquidation NAV is under 2 %;
- no UTC day is worse than -0.5 %;
- at least 80 % of hours ticked cleanly.

Passing earns a review for a testnet or real-money shadow. It does not earn capital (GROUND_TRUTH 5).

**Control (not built yet; proposed).** The same book selects by the live predicted rate instead of trailing realized funding.
Research D 3 found that 45 % of live spikes invert within 7 days. The control would show whether the persistence filter is what earns.

**One cluster.** Two sleeves, one registration. Every change of `PARAMS` shows up as a new `params_sha256` in the chain, and that is a
new trial.

**Known limits** (from the module docstring):
- Taker fills only.
- Hourly ticks cannot see an intra-hour liquidation.
- Fees are the base tier and unverified. Binance spot is 10 bp; the USDCUSDT fee of 10 bp may be exempt.
- Leg risk is not modelled.
- Idle USDC earns nothing.

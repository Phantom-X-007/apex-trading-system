## `lockup_short`: the unlock effect moved to equities on `xyz` (one cluster; registered 2026-11-20 before any run)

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

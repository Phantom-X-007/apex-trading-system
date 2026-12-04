# APEX full-system audit, 2026-11-21

Code audited: the owner's PC at `ce2f50a` (branch `feat/agent-desk`), with a read-only, key-free snapshot of `state/` and `reports/`
taken at 03:00 UTC. Five parallel workstreams; GPT's interrupted first pass (`docs/audit/codex/`) was verified, not copied.
Nothing touched an exchange, a key or the live folder. Fixes are on this branch (`audit/full-system-20261121`) only.

| Part | File | Findings |
|---|---|---|
| Strategies and research process (sections 2, 8, 11) | `parts/strategies.md`, `STRATEGY_TABLE.md`, `docs/pending/audit_*.md` | S01-S21 |
| Execution, OMS, risk, data (3, 4) | `parts/execution.md`, `parts/worst_week.py` | E01-E17 |
| Control Center (6) | `parts/app.md` | A1-A19 |
| System map, ledger, operations (1, 5, 7) | `SYSTEM_MAP.md`, `parts/system.md`, `GO_LIVE_CHECKLIST.md` | Y01-Y20 |
| Venues and blind spots (9, 10) | `parts/venues_blindspots.md` | V01-V13 |
| Drafted fixes for the owner's go | `pending_fixes/*.md` | 17 drafts |

## 1. Summary for the owner (plain words)

**APEX is well built and honest about itself, but it is not ready for real money, at any size.** It has three reasons.

1. **No strategy has proved an edge strong enough.** The carry strategy, the core of the book, made money from late 2025 but lost
   from early 2024 to late 2025 *in the way it actually trades live*. The fix we tested (spreading trades across the week) failed its
   one-time fresh-data test. Once you allow for the 302 strategies tried, no book that trades or would trade clears the bar
   (S01, S03, S16; HL_EDGE 119 and 132).
2. **Live doesn't trade exactly what was tested.** New daily targets reach the book 1 to 35 hours late, at a drifting hour, while the
   research assumes a trade at the daily close (Y06, S02). The real-money book (5 % a coin) is also a different book from the testnet
   one (4x, mostly short): nothing has ever recorded how the real-money book would have done (S01).
3. **The PC can't be trusted to protect money.** It loses Hyperliquid for 9 to 14 hours on most nights. In those hours nothing can cut
   risk (E11, Y04). The kill switches also have weak spots: FLATTEN can stall on a single failed read, it removes the exchange stops
   before it closes anything, exchange stops follow the price away instead of capping a slow loss, and your phone can't see whether a
   HALT actually worked (E02, E03, E05, A9).

**What is solid:** the trade ledger verifies end to end. Research discipline (register first, open fresh data once) is real and caught its
own mistakes. No unsafe order appeared in hundreds of simulated crash-and-outage runs. The app's login, team-link and cross-site
protections held. Order sizes and prices follow the exchange's own rounding.

**What it takes to go live properly** (details in `GO_LIVE_CHECKLIST.md`):
- move the trading loop to a server in Tokyo, with alerts that work when the PC is off;
- fix the kill path: E02, E03, E05, E17, A9;
- record Binance's same-day funding rate. Hyperliquid's own data already carries it (`carry_sameday`, S-draft), which removes the
  carry's one-day lag without touching Binance;
- run a paper "twin" of the exact real-money book for several weeks;
- register the carry decision on both regimes and get a pass;
- then raise `HARD_CAP_USD` (now $5,000 in code) to the size the evidence supports. Capacity is not the limit: costs stay under the
  backtests' assumption up to $250k.

**Legal first:** APEX re-resolved Bybit, OKX and Binance through outside DNS, which got past Indonesia's filter (V01); removed
2026-12-04 (only Hyperliquid and data hosts keep the fallback). A VPN was considered; it is not a fix. Get counsel before any venue account, VPN or DNS workaround, and open accounts in the fund entity's name only where that
entity is allowed. A Tokyo server changes where we connect from, not who may trade (V11).

## 2. Top 15, ranked by what they could cost

| # | ID | Severity | What | Status |
|---|---|---|---|---|
| 1 | E11 / Y04 | critical | The PC loses Hyperliquid 9-14 h most nights; nothing can reduce risk then. Real money can't run on the PC | open: server move |
| 2 | S01 / S03 / S16 | high | No book that would trade has evidence that survives deflation at 302 trials; the pilot's book has no record at all | open: pilot twin, new registration |
| 3 | Y06 / S02 | high | Daily targets reach the book 1-35 h after the close at a drifting hour; research assumes the close | drafted Y06, S02 |
| 4 | E03 | high | FLATTEN cancels every exchange stop before closing; a dropped link then leaves neither | drafted |
| 5 | E02 | high | FLATTEN needs ~50 un-retried reads before its first close; one timeout delays it 5 min | drafted |
| 6 | A9 | high | The phone can't see whether HALT/FLATTEN worked, and there is no kill path when the app or PC is down | open: heartbeat, runbook |
| 7 | E05 | high | Exchange stops chase the price both ways; none fired in 70 synthetic worst weeks | drafted (OFF switch) |
| 8 | E17 / V03 | high | Second-machine alarm reads only 6 h back, skips a failed read and skips fills with no client id; a stolen agent key reaches the whole account | drafted V03; E17 open |
| 9 | V01 / V11 | high | DNS workaround around Indonesia's exchange filter; VPN considered; jurisdiction of the fund entity unchecked | V01 diff applied 2026-12-04; needs counsel |
| 10 | V02 | high | Idempotency assumes the venue drops a repeated client id; Binance/OKX don't after a fill, OKX refuses the id format | blocks any second venue |
| 11 | Y05 / E13 | high | The hourly job can't fit its steps: alerts run ~38 min in, recorders starved since 11-20 09:25, test suites and research compete on the same PC | drafted Y05 |
| 12 | Y11 / Y10 | high (fund) | The ledger records two paper books only: the carry book, testnet and any mainnet fill have no tamper-evident record; no outside party holds its hashes | built, OFF: fills lines + `ledger_verify --held` (docs/LEDGER.md) |
| 13 | M1, risk-committee exit band, funding stop (re-ranked in E) | high | Orders priced off a mid up to ~2 min old; exits fill only within 0.5 % of mid; the funding stop is loose for 5x | drafted, OFF: `apex/live/oms_switches.py` (docs/pending/oms_fixes.md) |
| 14 | S07 / S09 / S06 | medium | Forward and admission bars a zero-edge book passes 34-44 % of the time; the app calls books "ready" after 4 weeks of any gain; 43 modules allow a second holdout read | drafted S06, S07, S09 |
| 15 | Y07 / Y13 / Y03 | medium-high | Arming is an unsigned file any container can write; the mainnet loop never restarts after a reboot; the server move could fork the ledger | Y03 fixed; Y07 drafted; Y13 open |

Also important: `HARD_CAP_USD = 5_000` (mainnet.py:62) must change, by the owner, before any size above $5k. A testnet runner page shows
+1.70 % while the account is down 4.35 % (A6). A withdrawal reads as a drawdown and flattens the book (E09). V05: the stress module's
throttle can report absurd losses.

## 3. Fixed on this branch (each with a test that fails on the old code)

| Commit | ID | Fix |
|---|---|---|
| 9dd8a97 | A1 | The v2 page keeps no owner answers for team links and never stores owner links or the control log (GPT's finding, confirmed) |
| 3476175 | A2 | The live stream masks addresses for team links and ends when a link is removed |
| 720f272 | A3 | A page whose token is not the link this browser last opened is refused |
| ed8e009 | A4 | The LIVE pill is never green before a price was read ("NO PRICES") |
| fd01037 | A5 | Pages state the real 5 % per-coin cap and what a runner HALT does |
| fd9441d | A7 | A missing testnet address no longer points to the mainnet setup |
| e96f5ef | E01 | Stress outages keep marking the book and its funding (GPT's finding, confirmed) |
| f1aa823 | E07 | The mainnet signer refuses orders without this machine's id, builder fees and vault trades |
| 8abb918 | (PC DST failure) | The simulator remembers fsyncs on Windows; the PC's seed-3 failure was the simulator, and it exposed E17 |
| f2e9511 | S05 | `copy_book` gives no verdict on a record short of 90 % of its days (GPT's "two scored days", confirmed) |
| ff2620a | S08 | Five studies no longer print "PASSES DEVELOPMENT" after a failed holdout |
| d192129 | S12 | `cap_switch` opens its holdout only after a development pass, once, recorded first |
| 01e708d | Y01 | The quiet-loop watcher keeps watching the armed mainnet loop under HALT |
| aef6d44 | Y02 | The server's hourly loop records each step's duration |
| ec41edc | Y03 | The server writes the forward ledger only once it is the primary machine |

None of these changes a signal, a weight or a risk limit. E07 and Y01 are stricter-only. Nothing here is deployed to the PC yet.

## 4. Decisions only the owner can make

1. Legal counsel on venues, the DNS workaround (V01) and VPNs, and the entity for each account.
2. The server move (Tokyo) and when the PC stops trading.
3. Apply the drafted kill-path fixes: E02, E03, E04, E05, V03, Y07.
4. Apply the timing fixes Y06 and S02. They change when live trades, so they need a fresh registration of what is being tested.
5. Register `carry_sameday` (and the pilot twin), from `docs/pending/audit_*.md`.
6. Tighten the forward and admission bars (S07, S09) and refuse second holdout reads (S06).
7. `HARD_CAP_USD` and the deployment size, only after 2 to 6.
8. A8 (a typed phrase to lift a real-money HALT), A10 (rotate the owner link), A6 (which shadow the testnet runner page adds up).

## 5. Could not be verified here

There is no `data/` here (13 GB) and no exchange access. Each part lists the exact PC commands for:
- the cause of the night outages (Windows event log);
- real-history worst weeks;
- `rotation_calm`'s -12.25 % day;
- the funding-unit seam of 2026-04-03;
- the BinPerp field in a live `predictedFundings` reply;
- the holdout-opened files;
- live account figures against the exchange;
- alert and watchdog configuration;
- Hyperliquid's real behaviour on a repeated client id (check on testnet).

## 6. Tests

Each workstream ran the relevant tests before and after its fixes. All new tests fail on the old code and pass now. Full-suite runs here
show the same 5 environment-only failures before and after (container timing and package differences). The last full run on the owner's
PC (02:39 UTC): 3,782 passed, 1 failed (DST seed 3, explained and fixed in 8abb918).

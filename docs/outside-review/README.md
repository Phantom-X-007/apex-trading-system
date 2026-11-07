# Apex: an outside second opinion

7 Nov 2026. Read against branch `feat/agent-desk` at commit 2064891. The full reports are next to this page: `AUDIT.md`, `LANDSCAPE.md` and `RUNBOOK.md`.

Phantom, your desk does something rare: it writes down every trial before running it and records what fails. This page is the one thing that setup can't give itself, an outside judge. A different AI family (GPT-6 Astra) tried to prove your best results wrong, and a second agent checked what changed on Hyperliquid this month. Every point below has a file, a command or a source behind it, in the reports.

## The short version
- **Real:** the HYPE funding income. It was rebuilt independently from 16,846 hourly funding prints: about 10–12% a year before costs, over the last 90 to 365 days. 17 of the 25 core Hyperliquid perps trading more than $5M a day, including BTC, ETH and HYPE, sit exactly on the 10.95% a year funding floor. That makes this income more structural than crowd-driven.
- **Overstated:** the 82–129% stacked books. These are ten months of history the desk had already seen. They were chosen after that history was looked at, half the gain comes from the weekend fade, and the return shrinks steeply with size.
- **A planning range we'd stand behind:** roughly **3–8% a year for `hl_core`** and **5–25% for the stacked books**, with zero or a loss still possible. This is a judgement, not a measurement. Only the forward record can narrow it.

## The five findings that move the number most
1. **Selection on months already seen.** The held-back test months were reused, and `full_stack_90` was added after its test months had been looked at (`HL_EDGE.md:1644`). Redone at the honest 170 trials, the luck-corrected Sharpe test (DSR) for `hl_core` comes out at about 0.894 against your 0.90 gate. It used a fixed variance from the old 6-cluster book (`factors.py:116`) instead of measuring it from the current search.
2. **The weekend fade can't hold real money yet.** Removing it takes `full_stack_90` from 108.2% to 60.8%. It rests on 43 weekends, and the best 3 carry half its gain. In one rebuilt trade (RIVN, 6 Apr 2026), the whole fade allocation went into a market that traded $659 in its first four hours.
3. **Size.** Your own impact model takes `full_stack_w` from 82% to 57% at $100k, and to 15% at $1M (`HL_EDGE.md:1351`).
4. **Past positions are rebuilt, not archived.** `hl_shadow.py:451` rebuilds the past and overwrites the daily file. Unlock schedules are today's versions, used for past dates (`data/unlocks.py:1`). So a forward day can rest on a position nobody had at the time.
5. **Small accounting leaks.** Costs come from weight changes, not from the unit trades needed to hold those weights (about half a point a year off `hl_core`). Positions also close a day early when the next price is missing, which uses future knowledge (`hl_edge.py:218`).

## What changed out there that helps
- **Idle cash earns about 3.2%** under portfolio margin: unused USDC is lent out and still counts as margin. That attacks the "no yield on cash" drag that cut the macro book from 1.00 to 0.62. Worth a re-run.
- **98 of the 120 `xyz` markets accept isolated margin only.** Apex doesn't check this yet, and those positions can't share margin.
- **Order code:** ccxt fills "market" orders up to 5% away unless you pass `slippage`. The dead-man switch (`scheduleCancel`) won't arm until an address has traded $1M.
- **Staking 100 HYPE cuts every fee by 10%.**
- **About 8 months of real order-book history can be bought** (0xArchive, from $49 a month). That gives real maker-fill odds now, instead of after weeks of recording.

## Good news on costs
Measured on the real mainnet order book at your paper runner's own decision time, your cost assumptions are conservative. The HYPE perp short costs 4.6 bp against 6.5 bp assumed, and the HYPE spot buy 7.2 bp against 9.0 bp. Fees are nearly all of the cost; the book itself costs about 0.1 bp at $3k.

## What's in the pull request
Seven commits on top of `2064891`. Nothing changes any strategy, and nothing touches orders or mainnet.
- **A forward ledger nobody can quietly rewrite** (`apex/fund/ledger.py`, run each hour by `hl_tick`), for `hl_core` and `full_stack_b`:
  - Each line records the units held before they earn, then closes the hour at real mids. Funding is modelled from every published settlement, each at its own hour's public price. Borrow is modelled at the venue's rate. Both are labelled modelled, because a paper book has no account to be paid in.
  - It trades at prices walked through the live order book.
  - It keeps every input, including a dated archive of the unlock schedules.
  - It chains to the line before and is time-stamped within seconds by DigiCert and Sectigo, and later into Bitcoin through OpenTimestamps. All of it is free, needs no account, and puts no secret on the server.
  - `ledger_verify.py` needs only the standard library. Anyone can be handed the folder and re-check every number, signature and archived input. Only hours covered by a verified time-stamp count as proven: the verdict uses proven hours alone, and any failed check rules out CANDIDATE. A scoreboard shows each book against its backtest band, your registered rule and the audit's range.
  - Send the newest hash to someone outside once a week, and not even you can swap the record later.
- **Your `deploy/` setup, fixed and run end to end.** As shipped, three things would have broken a server run:
  - the recorder crash-loops when root made the data folders;
  - scikit-learn is missing from the image, so four paper books would never score;
  - a short API error skips the hour's limit checks.

  These are fixed, a dead-man alert is added, and the recorder plus six hourly ticks ran on live data. `RUNBOOK.md` covers the rest: about €7–9 a month (OVH VPS-2, EU; Hetzner is out of stock). The server is yours to choose.
- **Test network:** your `hl_core_exec` now signs and sends. The exchange accepted the signature and refused only for lack of funds. The faucet pays only addresses with a mainnet deposit, so claim it with your own account. Testnet books are useless for cost (test HYPE traded at 1,495 against 79 on mainnet), which is why costs were measured on mainnet instead.
- **Maker-first: not built, on purpose.** Your own registered rule needs 30 days of tape first. The server reaches that around 7 Dec; `python -m apex.hl_maker` then gives the verdict.

Full suite on the branch: 825 passed, 2 skipped. A different AI family reviewed every commit, and its findings on the ledger were fixed and re-checked. It ran live on public data: the first line was time-stamped within seconds, and the verifier printed PASS.

## One thing only you can check
**Indonesia's PMK 50/2025:** 1% final tax on transaction value through foreign platforms (pajak.go.id, 9 Sep 2025). If that reaches perp notional, a book that trades its capital about 50 times a year would pay about half its capital in tax every year. Please ask a local tax adviser before any real money.

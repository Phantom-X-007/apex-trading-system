# What changed outside Apex that matters

Written 7 Nov 2026, 08:02 UTC (16:02 WITA). Read against `docs/HL_EDGE.md`, `docs/FUND_PLAN.md`, `docs/SYSTEM.md` and `deploy/README.md` at commit 2064891.

**How this was checked**
- "Live" means I read it myself from `api.hyperliquid.xyz/info` or `api.hyperliquid-testnet.xyz/info` between 07:53 and 08:00 UTC today.
- Doc quotes were re-read from saved copies of the pages.
- "Inference" marks my own reasoning, with its basis.
- Items the desk already knows are left out unless the facts changed.

**Headline**
- Hyperliquid's fee, portfolio-margin and rate-limit pages have not changed in the last 60 days. That was checked by comparing Wayback snapshots from 24 Aug, 21 Sep and 24 Sep with today's pages.
- So the value here is not news. It is seven things Apex has not used, or has modelled wrongly.

---

## 1. Idle cash already earns about 3.2% under portfolio margin: no new venue or contract is needed

**Fact**
- The portfolio-margin FAQ says: "Under PM, any idle USDC balance is automatically supplied to earn yield." The trading page says accounts "automatically earn yield on all borrowable assets not actively used for trading."
- Sources: hyperliquid.gitbook.io/hyperliquid-docs `support/faq/portfolio-margin` and `trading/portfolio-margin`. Both pages are undated; I read them today.
- So the supplied USDC is the margin balance, with no transfer and no lockup. We saw this on six public PM accounts with no open positions: supplied USDC equalled their full USDC balance to the cent.

**Live rate (07:55 UTC)**
- Supply 3.218%, borrow 5%, utilisation 71.5%, $632.8M supplied.
- The supply rate fits 5% × utilisation × 0.9: 0.05 × 0.7151 × 0.9 = 3.218%. My inference from that: while utilisation stays at or under 80%, supply can't pass 3.6%. Above 80% the rate jumps.
- Rate history, from DefiLlama, which only has data from 21 Oct: October averaged about 5.5%, in a range of 3.4–16.9%.

**What it changes in Apex**
- Cluster 140 can stop being "an estimate … cash needed for margin may not be free to lend". Idle cash earns under PM as a matter of design.
- Cluster 33 and the macro book should be re-run with cash at the recorded live rate instead of zero. The desk's own lesson 9 names "no yield on cash" as one of the three drags that took that book from Sharpe 1.00 to 0.62.
- My inference: a 6%-vol book that keeps most of its capital idle would get about +2.5%/yr, which is large next to 6% vol. The rerun is the test.

**Limits that come with it**
- PM and unified accounts are capped at **50k user actions a day**. Standard mode has no cap.
- The account must be flat to switch on PM, and its value must be above $10k.
- Liquidation then covers the whole account.
- USDC locked as isolated margin is not idle (see item 5).

**Rejected options**
- **HyperEVM money markets:** HyperLend 6.6%, at 92% utilisation with about $4.3M withdrawable. Felix USDC 7.75%, but only $3.2M deposited. Both are smart-contract risk, and the money stops being margin. Other HyperEVM protocols lost $1.5M in Apr 2026 and $1.28M in Oct 2026 (DefiLlama hacks).
- **HLP:** live APR −0.02%. It shrank from $180M to $151M in the last month. It is a trading book with a 4-day lockup, not cash.
- **USDH:** supply rate 0.52%.
- **Tokenised T-bills:** none found on HyperEVM.

## 2. Months of real order-book history can be bought now, so the 30-day wait for tape can go

Apex's maker test needs "at least 30 days of tape", and its cost measurements rest on 1–2 days of its own recording. These sources exist today (each one's docs read today):

| Source | Coverage | Price | What it allows |
|---|---|---|---|
| **0xArchive** (0xarchive.io/pricing; PyPI `oxarchive` 1.14.0) | HIP-3 books from 2026-02-16. **L4 order-by-order and full-depth L2 from 2026-03-11.** Core perps from 2023-04-15 | Free tier covers the last 30 days. Full archive from **$49/mo**. Parquet $3/GB (L2), $4/GB (L4) | True queue position on `xyz` for about 8 months. That is the only source of real maker-fill odds |
| **Tardis.dev** (docs.tardis.dev/historical-data-details/hyperliquid) | Hyperliquid from 2024-10-29. **`xyz` from 2025-12-02.** 20-level books about every 5.4 s; 5-level books every 500 ms from 2026-06-17 | $350–3,000/mo. The only price source is a competitor's blog (20 Sep), so unconfirmed | About 11 months of `xyz` and core trades and depth |
| **Hydromancer Reservoir** (docs.hydromancer.xyz) | 1-minute, 20-level snapshots of every HIP-3 dex, updated daily, requester-pays S3 | AWS transfer cost only | Spread and depth cost curves. Too coarse for queue position |
| **Hyperliquid's own S3** (docs `historical-data`) | `hl-mainnet-node-data/node_fills_by_block` includes HIP-3: a public repo built `xyz:CL` candles from it. `hyperliquid-archive` L2 is uploaded about monthly and "may be missing" | AWS transfer cost only. Both buckets return 403 without AWS credentials (checked) | Every fill on the venue, including both wallets |

**What it changes**
- The maker-first bar and the cost-against-assumption check can run this week on about 8–11 months, instead of in December on 30 days.
- NautilusTrader 1.231.0 (2 Aug 2026) lists Hyperliquid spot, perps and HIP-3 as stable. Its backtester has a Tardis loader and `queue_position=True`, so no fill simulator needs building.
- **The $49/mo is spending, so it is your call.**

## 3. Four faults in the order path Apex already has, all fixable inside ccxt

`apex/desk/execution.py:171` sends `create_order(sym, "market", …, price, {"reduceOnly", "clientOrderId"})`.

- **A "market" order can fill up to 5% away.** ccxt turns Hyperliquid market orders into IOC limits at `defaultSlippage: 0.05` (ccxt `hyperliquid.py` line 238, read in a clone of master). Apex passes no `slippage`.
  - On a thin `xyz` or small-cap book, one bad sweep could cost more than a year of expected edge.
  - Fix: pass `{"slippage": …}` sized to the measured book.
- **Fill size is read from the order reply** (`r.get("filled")`). ccxt open issue #30839 (13 Oct 2026) says that number is overstated on capped reduce-only orders.
  - Fix: reconcile from `userFills` by `cloid`.
- **Maker-first is one parameter plus a re-quote loop.** ccxt supports `postOnly=True` / `timeInForce="Alo"`.
  - Live fee schedule: perps 1.5 bp maker against 4.5 bp taker, spot 4 bp against 7 bp. That is 3 bp saved per side if it fills.
  - Maker rebates need 0.5% or more of venue maker volume, which is out of reach.
- **The dead-man switch is not available to a new account.** `scheduleCancel` refuses to arm until the address has traded $1,000,000. The refusal text in ccxt is "Cannot set scheduled cancel time until enough volume traded. Required: $1000000". It also triggers at most 10 times a day.
  - The hourly limit runner can't count on it. Keep the server watchdog and alerts as the safety layer.

**Also**
- `pyproject.toml` allows `ccxt>=4.2`. HIP-3 market loading needs a recent version: 4.5.92 came out 4 Nov 2026, and this Mac has 4.5.45. Pin a floor.
- Per-address request budget: 1 request per $1 traded, plus a 10,000-request starting buffer (docs `rate-limits-and-user-limits`, unchanged since 24 Sep). My inference: a maker loop that re-posts every minute across 50 coins would use up a $10k account's budget in days. Cap re-posts per rebalance.
- Weekly network upgrades bring about 20 minutes of post-only or downtime: 25 Oct and 31 Oct at 09:30 UTC, and **today at 08:15–08:35 UTC** (hyperliquid.statuspage.io). Keep rebalances and the limit pass out of announced windows.

## 4. The testnet can prove order mechanics but probably not portfolio margin

- **Faucet:** it needs a prior **mainnet deposit from the same address** and gives **1,000 mock USDC** (docs `onboarding/testnet-faucet`, undated).
- **Testnet API (live):** answers, lists 278 dexes including `xyz` with 37 live markets, and shows tiny volume. The HYPE book returned an empty side, and the funding rates are not real.
- **What it changes:**
  - `pm_core` was registered as not real "before portfolio margin is seen working on a testnet account". PM needs more than $10k of account value.
  - My inference: the faucet's 1,000 USDC can't switch it on unless testnet enforces the limit differently. That is unconfirmed.
  - So the path is: testnet for signing, order types, ALO and reduce-only. Then the PM offset and real costs can only be proven with a small mainnet account.
  - The mainnet deposit the faucet requires is a real-money step, and your call.

## 5. Most `xyz` markets are isolated-margin only, and half the builder dexes have shut

**Isolated-only markets (live)**
- 98 of 120 live `xyz` markets are `marginMode: noCross`. Cross margin is allowed on only 22: XYZ100, SP500, TSLA, NVDA, GOLD, INTC, META, AAPL, MSFT, GOOGL, AMZN, MU, SNDK, CRCL, SKHX, SILVER, CL, BRENTOIL, DRAM, SPCX, SKHY, ANT.
- Portfolio margin nets only cross positions. The HIP-3 page says "All HIP-3 DEXs are included in portfolio margin".
- trade.xyz's ADL page says its backstop covers only cross markets.
- Apex never reads `marginMode`: no match anywhere in `apex/`.

**What that changes**
- On isolated markets, the weekend fade, the macro book (EUR, JPY, COPPER, NATGAS, EWJ and TLT are all isolated) and the margin model in `hl_hold margin` each need margin set apart per position.
- That margin earns nothing (see item 1) and is more exposed to ADL.
- Read `marginMode` with `growthMode`, and redo the margin and idle-cash figures.

**Fees outside growth mode**
- GOLD, MSTR, BMNR, STRC and PURRDAT are not in growth mode, so they pay 9 bp. Apex already reads `growthMode`.

**Builder dexes shut**
- Five of the 10 dexes in `perpDexs` have **every market delisted**: Felix (`flx`), Ventuals (`vntl`), HyENA (`hyna`), Kinetiq (`km`) and dreamcash (`cash`).
- Each of these five used a non-USDC collateral: USDH, USDE or USDT0.
- Only the USDC-collateral dexes still trade: `xyz` 120 markets, `para` 33, `io` 14, `mkts` 1. I could not find their delisting dates.
- This shows sub-venue risk in the record, not in theory: a builder dex can close entirely.
- What it changes: a per-dex exposure cap, an alert on `isDelisted`, and no exposure to dexes with non-USDC collateral.

## 6. Indonesia: crypto perps are legal on licensed local venues; offshore use is a grey area; the tax could matter more than the law

This is research, not legal advice. Sources were read on 7 Nov 2026.

**Allowed**
- Crypto derivatives, including perps, are legal on **OJK-licensed** venues since **POJK 23/2025** took effect on 10 Nov 2025 (ojk.go.id POJK 23/2025 page; OJK press release SP 210, 4 Dec 2025).
- Customers must pass a knowledge test first.
- Licensed local volume was Rp5.8 trillion in Sept 2026 (Kontan, 6 Nov 2026).

**Offshore venues**
- The penalty in Pasal 304 UU P2SK (5–10 years, Rp1bn–1tn) applies to unlicensed **operators**.
- OJK, Satgas PASTI and Komdigi had stopped 228 platforms by May 2026, including Binance, OKX, KuCoin, MEXC and Coinbase (InvestorTrust, 5 Aug 2026). This explains the OKX block.
- **No source found penalises a user.** OJK's message to users is that their funds are "tidak terlindungi" (unprotected).
- **Hyperliquid appears on no Indonesian list found.** That is an absence of evidence, not proof.
- Komdigi did block on-chain Polymarket in May 2026 (Bisnis, 25 May 2026). So a block of Hyperliquid's front end is possible.

**Stock, index, gold and oil perps**
- These fit no Indonesian licence category found.
- Bappebti blocked 812 offshore commodity-futures sites in Jan–Sep 2026, and gold and forex are a stated focus (Suara, 8 Oct 2026).
- My inference: the `xyz` books carry more block and legal risk than the crypto books.

**Tax**
- **PMK 50/2025** (from 1 Aug 2025) charges a final tax of 0.21% of transaction value through licensed local platforms and **1% through foreign platforms**. The trader pays it himself if the platform doesn't collect (pajak.go.id, 9 Sep 2025).
- A secondary source (Pajakku, 9 Dec 2025) says derivatives are covered.
- My inference: if 1% of notional applied to perp trades, a book turning over about 50 times a year would pay about 50% of capital a year in tax, which would end every book here. I could not confirm whether it applies to perp notional, to PnL, or at all to a DEX or to stock perps.
- **This is the one item that could change the whole project.** Phantom should ask an Indonesian tax adviser before any real money.

**Two notes**
- The June 2026 P2SK revision could change Pasal 304. I could not find its text.
- A server outside Indonesia fixes the network reach (OKX, Binance futures), but it does not answer the legal question.

## 7. Small and certain: fee discounts, and a reality check on carry

**Fee discounts (live `userFees`)**
- Staking more than 10 HYPE (about $790) cuts all fees by 5%. More than 100 HYPE: 10%. More than 1,000: 15%.
- A referral code gives 4% off the first $25M of volume. I could not confirm whether it stacks with the staking discount.
- Staked HYPE is **not** portfolio-margin collateral: the docs list spot balances only, and unstaking takes 7 days.
- Live staking APR is 2.13–2.24% (`validatorSummaries`), not the 2.37% in `HL_EDGE.md`.
- My inference: staking 100 HYPE outside the sleeve is worth it at any size where fees run above about $80 a year.

**Funding now (live)**
- 17 of the 25 core perps with more than $5M daily volume sit exactly on the 10.95%/yr floor. BTC, ETH and HYPE are all on it.

**A live book to compare with**
- The largest live delta-neutral funding book, Ethena's sUSDe, pays 5.0% (30-day mean) on $1.2B (DefiLlama, today).
- I found no audited live record of a book comparable to `full_stack`. Of the open Hyperliquid vaults with more than $300k, four are named for hedged or neutral strategies, with live APRs from −23% to +29%.
- My inference: forward expectations for carry should start nearer the floor-plus-alts reality than the backtest's +22%. The 12-week forward run stays the only judge.

---

## Not found or not confirmed
- No Hyperliquid incidents (ADL, oracle, halts) were found for Sep–Nov 2026. The status page only covers 24 Oct onward, and X and Discord could not be read directly.
- Which portfolio-margin cap is right: the trading page says under $25M, the FAQ says under $5M. Plan under $5M.
- Whether testnet enforces the $10k minimum for portfolio margin.
- Whether USDC held as initial margin on cross positions earns under portfolio margin.
- Delisting dates of the five dead dexes.
- Tardis prices from a primary source.
- Indonesia's 1% tax as applied to perps.

Raw data is in this session's scratchpad: `api/` holds the live API dumps, `dl/` the doc pages and Wayback snapshots, `repos/` the ccxt source and Nautilus docs.

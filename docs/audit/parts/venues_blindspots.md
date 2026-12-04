# Audit part V: multi-venue and Intafaced readiness (section 9) and the eight blind spots (section 10)

Workstream "venues-and-blind-spots", branch `audit_venue`, base ce2f50a. Read-only towards every venue: no order, no key, no venue call
(none is reachable from here). Venue facts below are from the venues' own documentation fetched on 2026-11-21 unless marked; anything that
was not fetched is marked "confirm". Stress figures in section 4.1 are **synthetic paths** run through `apex/stress_committee.py` on the
books it builds from the read-only `state/` snapshot (2026-11-21 03:00 UTC); no historical data (`data/`) was used.

Tests run here: `tests/test_venue_profiles.py tests/test_venue_recorder.py tests/test_funding_exits.py tests/test_stress_committee.py
tests/test_venue_calendar.py`: **60 passed** (59 s). No code in the repo was changed; three drafted fixes are in `docs/audit/pending_fixes/`
(V01, V03, V05) and the scenario script is `docs/audit/parts/venues_blindspots_stress.py`.

## 1. Summary for the owner

Today APEX can only trade Hyperliquid, and nothing else is close: every other venue is a data download at most, and two of them (Bybit,
OKX) and Binance's live API do not even resolve from the PC because of Indonesia's filter. The most valuable "second venue" is not a
trading adapter but a **read-only Binance feed, once counsel confirms the owner may use Binance's live API** (a server abroad is for latency,
never for reaching a venue the owner is not eligible for): the live carry trades a day late only because the PC
cannot see Binance's live funding, and that day of lag is what turned the carry's registered Sharpe into about zero in `cap_study`. Before
any other venue trades, APEX's core idempotency rule has to be rebuilt per venue: Binance and OKX only refuse a repeated client id while
the first order is still open, so APEX's "resend the same id and the venue drops it" would double-fill an IOC there, and OKX would refuse
APEX's 34-character ids outright. On the blind spots: the book is roughly market-neutral, so a 2022-style crash on its own *makes* money in
the synthetic test; what hurts is crowded shorts squeezing while longs fall (about 10 % on the testnet copy, 3.7 % on the pilot, in 48
hours) and the edge simply reversing (testnet loses its full 25 % stop in 11 days at 5x; the pilot is flat at 10.6 % on day 4). A stolen
agent key can trade the whole account balance, not just the $5,000 cap, and the alarm that should catch a second trader ignores orders
sent without a client id, which is exactly what an attacker would send. Hyperliquid has had three manipulation events with HLP losses in
2025 (JELLY, the March ETH whale, POPCAT), a 37-minute API outage in which traders could not close, a deposit and withdrawal pause, and its
first cross-margin auto-deleveraging; APEX has no second venue to hedge on in any of them. The legal side is open everywhere: which entity
trades where, whether the DNS workaround and a VPN are allowed from Indonesia, Indonesia's 0.21 % / 1 % final tax on crypto sales from
August 2025, Kalshi's conflicting statements on non-US users. Get counsel before mainnet scales past the pilot.

## 2. Findings

Counts: **high 4, medium 6, low 3.** "Blocks mainnet" means the $100k-$205k deployment unless the line says the pilot.

### V01 (high): the DNS fallback reaches exchanges Indonesia's filter blocks; a VPN is under consideration
- Area: venues, legal. `apex/netfix.py:30` (`HOSTS` includes `binance.com`, `bybit.com`, `okx.com`), installed in every APEX process (netfix docstring line 15).
- Scenario: research downloads and, later, any adapter reach Bybit/OKX/Binance's live API by resolving their names over DNS-over-HTTPS
  abroad, or through the VPN the handoff mentions (docs/AGENT_HANDOFF.md:751 "Binance live side still blocked by the ISP (owner to choose
  NordVPN or a Tokyo server)"). The repo's own rule for Polymarket/Kalshi is that the block "is not to be worked around" (docs/HL_EDGE.md:1256).
- Evidence: handover section 3 ("The PC's DNS cannot resolve Bybit/OKX (Indonesia's filter)"); HL_EDGE line 4627 (downloads still fail on
  getaddrinfo). Indonesia's ministry has blocked hundreds of unlicensed crypto exchange sites at Bappebti's request ([detik.com, 2023](https://inet.detik.com/law-and-policy/d-6685046/ratusan-exchanger-kripto-nakal-diblokir-kominfo));
  supervision moved to OJK on 2025-01-10 ([OJK](https://ojk.go.id/en/berita-dan-kegiatan/siaran-pers/Pages/Bappebti-Transfers-Regulation-and-Supervision-Duties-on-Digital-Financial-Assets-Crypto-Assets-and-Derivatives-to-OJK-BI.aspx)).
  Not established: whether `api.hyperliquid.xyz`'s 68 lookup failures (netfix docstring) were the same filter.
- Fix: counsel's written answer per venue and per entity before any adapter or VPN; until then the conservative diff in
  `docs/audit/pending_fixes/V01.md` (filtered venues out of the fallback, owner flag to add them back). Effort S.
- Blocks mainnet: **yes** for any filtered venue; for the Hyperliquid pilot only if the PC check shows HL is filtered too. Status: diff
  applied 2026-12-04 (netfix leaves binance.com/bybit.com/okx.com out unless the owner's counsel-backed flag file clears one; PC check:
  `python -m apex.netfix_check`); the legal question itself still needs counsel.

### V02 (high): the idempotency contract (same client id, venue drops the repeat) holds on no venue's documentation
- Area: OMS, adapters. `apex/desk/execution.py:653-654` (`_cloid` = `"0x"` + 32 hex = 34 characters), mainnet ids the same length
  (`apex/live/mainnet.py:325-326`); the rule as written in docs/GROUND_TRUTH.md section 0.2 ("the venue drops repeats").
- Scenario: a pass times out after an IOC filled, retries or restarts (DST-4: a second pass in the same hour re-sends the first pass's ids)
  and sends the same id again. On Binance USD-M the id must be "a unique id among open orders" ([Binance New Order](https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api));
  on OKX "clOrdId uniqueness check is only applied towards all pending orders" ([OKX](https://www.okx.com/docs-v5/trick_en)). A filled IOC
  is not open, so the repeat is a **second fill**. Hyperliquid documents cloid only as "an optional 128 bit hex string" and says nothing on
  duplicates ([exchange endpoint](https://hyperliquid.gitbook.io/Hyperliquid-docs/for-developers/api/exchange-endpoint)); the DST harness
  had to assume both answers (docs/DST_FINDINGS_2026-11-20.md:121). OKX also caps clOrdId at 32 alphanumeric characters, so every APEX id
  (34, with "0x") would be refused. Bybit: 36 characters, "always unique", scope undefined. Kalshi's `client_order_id`: no uniqueness stated.
  Polymarket orders carry server-assigned ids. MT5 `order_send` documents no idempotency.
- Fix: the adapter contract in section 3.3: a per-venue id codec; a durable sent-record written before the send (generalise
  `state/mainnet/sent_cloids.jsonl`); after any timeout, look the id up (`GET order by origClientOrderId`, OKX `clOrdId`, Bybit
  `orderLinkId`, HL `orderStatus` by cloid) and never resend an id whose outcome is unknown. On Hyperliquid, measure the duplicate answer
  once on the testnet (owner's go: it is an order). Effort M.
- Blocks mainnet: **yes** for any second venue; for the HL pilot it is DST-4's open item. Status: open.

### V03 (high): a stolen agent key reaches the whole account, and the second-trader alarm ignores orders without a client id
- Area: security. `apex/live/mainnet.py:1541` (`return False  # no id: placed by hand`), `:1353` (`within_cap` exempt while armed).
- Scenario: the attacker trades the account through illiquid markets against their own resting orders, sending no cloid. No foreign-fill
  HALT; the 3 % day stop trips at the next 5-minute look (`WATCH_MIN = 5`, mainnet.py:115) after a 20 s confirm (hl_core_exec.py:66),
  flattens, and the attacker keeps trading until the owner revokes the agent from the main wallet. If more than the cap was deposited after
  arming, all of it is exposed: the book is sized on min(equity, cap) but the key is not, and `within_cap` gates arming only.
  Hyperliquid: a master's API wallets act "for the master account or any of its sub-accounts" ([Nonces and API wallets](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/nonces-and-api-wallets)),
  so sub-accounts are no wall.
- Fix: `docs/audit/pending_fixes/V03.md` (behind a KEY_GUARD flag: no-cloid fills while armed are foreign unless a fresh MANUAL flag; over
  cap while armed holds openings and alerts) plus a runbook item: APEX on its own master wallet holding nothing else, master key on a
  hardware wallet never on the APEX machine. Effort S.
- Blocks mainnet: **yes** above the pilot; recommended before the pilot is armed. Status: drafted.

### V04 (high, economic): the carry's one-day lag is a network artefact, and a read-only Binance feed is the venue work worth most
- Area: venues, research-to-live parity. `apex/fund/hl_shadow.py:8-9` ("The live feed for Binance funding is unreachable from this
  connection, so the signal is rebuilt from Binance's published premium files, which appear a day later"), `:371`.
- Scenario: the registered carry record used the same-day Binance signal; live sees it a day late; `cap_study` (HL_EDGE 119) found the live
  form's development Sharpe about 0 and the pilot held. A machine that can read Binance's public funding/premium endpoints live would give
  the live book the registered timing.
- Fix: (1) counsel on reading Binance public data from a server abroad (V01); (2) a read-only Binance market-data adapter on the server;
  (3) a registration in `docs/pending/` before any use: "carry on the same-day signal, live", judged forward, since the same-day record's
  dates have all been seen. It competes with `carry_timing` (HL_EDGE 132) and must say how the two are told apart. Effort S (adapter) +
  registration. Blocks mainnet: it is the existing hold. Status: open (proposal; the registration is the main agent's to merge).

### V05 (medium): `stress_committee`'s throttle cut runs away when a leg's carry part is larger than the leg
- Area: risk measurement (not this workstream's file). `apex/stress_committee.py:431`.
- Evidence: on today's testnet book, an "edge reversal" path reads loss 1,505,866,925,702 (share 1.034 grows each cut to 6.66, then 3.5e12).
  Seven legs have carry share 1.02-1.06 (another sleeve nets against carry on the coin). Test fails before, passes after; module tests 30 passed with the diff.
- Fix: `docs/audit/pending_fixes/V05.md`. Effort S. Blocks mainnet: no. Status: drafted (validated in a scratch copy).

### V06 (medium): every Hyperliquid failure mode leaves APEX with no second place to act, and all capital on one chain and one stablecoin
- Area: risk, venues. No order path outside Hyperliquid (`apex/venue_profiles.py:49-70`, `order_path` none for all others).
- Evidence (section 4.2): 2025-07-29 API outage of about 37 minutes in which "traders were unable to close positions" ([The Block](https://www.theblock.co/post/364798/hyperliquid-outage-api-traffic-spike-not-hack-vulnerability-exploit));
  2025-11-12 deposits and withdrawals paused during the POPCAT event ([The Block](https://www.theblock.co/news/defi/2025-11-12-hyperliquid-pauses-deposits-withdrawals-popcat-trading-scheme-speculation-378606)).
- Fix: keep only working capital on Hyperliquid and sweep the rest out on a schedule; a small, owner-armed emergency-hedge adapter
  (BTC/ETH perps only) on one CEX the entity may legally use; a "venue halted" state that stops new openings and pages the owner. Effort M.
- Blocks mainnet: no for the $5k pilot; **yes** before $100k. Status: open.

### V07 (medium): the carry universe has no defence against the manipulated small-cap markets where Hyperliquid's 2025 incidents happened
- Area: strategy/risk. `apex/hl_edge.py:227-230` (`universe`: top 50 by 30-day volume, $1M floor, 10 days minimum, nothing else).
- Evidence: today's testnet book holds GRAM, PONS, CHIP, USELESS, XPL, ASTER, WLFI, FARTCOIN, TRUMP and kPEPE among 51 legs (snapshot);
  XPL is the market whose pre-market hyperp rose about 2.5x in a squeeze in August 2025, with standard liquidations moving to ADL within
  minutes ([The Block](https://www.theblock.co/amp/post/368486/hyperliquid-new-safeguards-following-whale-driven-xpl-pre-market-liquidations)).
  JELLY was frozen and delisted by validator vote ([The Block](https://www.theblock.co/post/348314/hyperliquid-delists-jellyjelly-memecoin-amid-whale-manipulation-fiasco)).
  The testnet copy allows 125 % of equity in one coin (stack_exec.py:42); the pilot 5 %.
- Fix: register a universe filter (listing age, Hyperliquid's share of global open interest, no hyperps) as its own trial; add a
  "frozen and settled at a set price" shock to the committee. Effort M. Blocks mainnet: no (5 % cap bounds it). Status: open.

### V08 (medium): alerts and the dead-man ride on a public ntfy.sh topic whose only protection is its name
- Area: security, operations. `apex/alert_config.py:20` (`DEADMAN_ID = "apex-deadman"`, a constant in the repository), `apex/app/controls.py` `a_alerts` (`server="https://ntfy.sh"`).
- Scenario: whoever learns the topic (a screenshot, a cached owner page, a shared phone) can read every alert, post fake ones, or cancel the
  waiting dead-man message: ntfy says the topic "is essentially a password", and a DELETE to the topic and sequence id cancels a scheduled
  message ([ntfy publish docs](https://docs.ntfy.sh/publish)). Silencing the dead-man is the step an intruder wants first.
- Fix: an ntfy access token on a reserved topic (or a self-hosted server), and a second, authenticated channel (healthchecks.io is already
  supported) required for mainnet. Effort S. Blocks mainnet: no (recommended). Status: open.

### V09 (medium): the Deribit profile has the wrong fees and the wrong funding clock
- Area: research costs. `apex/venue_profiles.py:60-61` (taker 5.0 / maker 0.0 bp, funding every 8 h).
- Evidence: Deribit standard tier perpetuals and futures are 1.5 maker / 3.5 taker bp; options 3 bp of the underlying capped at 12.5 % of
  the option price, plus 1.5 bp delivery on BTC/ETH options ([Deribit fees](https://support.deribit.com/hc/en-us/articles/25944746248989)).
  Funding is "calculated and paid/received continuously" and moved to cash at the daily 08:00 UTC settlement ([Deribit funding](https://support.deribit.com/hc/en-us/articles/31424939178397-Funding-Specifications));
  `settlements("deribit")` returns three discrete settlements. BTC-PERPETUAL is inverse (coin-margined), which the profile has no field for.
- Fix: pin `vol_premium`'s fee to its registered 5 bp first (HL_EDGE 118 registered "the Deribit taker rate in venue_profiles (5 bp ...)"),
  then correct the profile, add a CONTINUOUS carry kind and a margin-currency field. Effort S. Blocks mainnet: no. Status: open.

### V10 (medium): model decay is caught only by the drawdown stops; nothing watches the carry's own income
- Area: risk, research governance. Live: `dynamic.throttle` (1 - drawdown / 25 %, dynamic.py:84, 606) and the runner stops; the
  CUSUM / sup-F tests exist only in research (`apex/stress_committee.py:691-722`). `dynamic.allocate`'s cuts (10 % drawdown over 28 days,
  dynamic.py:65) govern the added sleeves, not the carry.
- Evidence: the committee's decomposition of the Hyperliquid carry sleeve: price Sharpe 0.73, **funding Sharpe 11.86**
  (reports/stress_committee_20261121T011026Z.md). The funding leg is so steady that a shortfall in funding received against the model's
  expected funding is visible in weeks, while total P&L needs about 550 days to separate a 1.34 Sharpe from zero at 95 % (minimum track
  record, normal approximation; the report gives 1.5 years).
- Fix: a weekly "funding captured vs expected" line per leg and for the book, alerting below a pre-set bar, as a registered monitor. Effort S.
  Blocks mainnet: no. Status: open.

### V11 (low): server location is not eligibility
- Area: legal. Polymarket blocks by the requester's IP: Singapore is close-only on the API, Japan close-only on the front end only, Indonesia
  and the BVI not listed ([Polymarket geoblock](https://docs.polymarket.com/api-reference/geoblock)). Kalshi's help page says "only available
  to residents of the United States" ([Kalshi help](https://help.kalshi.com/account/signing-up/is-kalshi-us-only)) while its 2025-10-10 post
  says it "supports participation from over 140 countries" ([Kalshi news](https://news.kalshi.com/p/kalshi-hits-5-billion-valuation-amid-international-expansion)).
  A Tokyo server would pass an IP check the owner's residence or entity might not. Fix: eligibility decided by entity and residence in
  writing, never by where the server sits. Effort S (a counsel item). Blocks mainnet: no. Status: open.

### V12 (low): `venue_profiles` cannot describe five of the eight venues it will have to
- Area: venues. `apex/venue_profiles.py:23-70`. No Polymarket, Kalshi or pump.fun profile (`solana_dex` is generic); no field for contract
  units (OKX swaps trade in contracts of `ctVal`; Deribit inverse in USD), margin currency, client-id format, rate-limit model, testnet URL,
  or key policy. Fix: section 3.3's profile fields. Effort S. Blocks mainnet: no. Status: open.

### V13 (low): two docstrings overstate what exists
- `apex/desk/execution.py:7-8` says "There is no mainnet venue in this codebase"; `MainnetVenue` is at `apex/live/mainnet.py:1015`.
- `apex/live/mainnet.py:14-15` says an agent "can never withdraw or transfer". Hyperliquid lists agent-signable `agentSendAsset` (destination
  must match the source address: moves between the account's own dexes and spot) and `cDeposit2` (into staking) ([exchange endpoint](https://hyperliquid.gitbook.io/Hyperliquid-docs/for-developers/api/exchange-endpoint)).
  No withdrawal, but an attacker can move collateral between dexes or lock tokens into staking. Fix: correct both texts. Effort S. Status: open.

## 3. Section 9: multi-venue and Intafaced readiness

### 3.1 What each adapter needs

Hyperliquid is the baseline (docs/GROUND_TRUTH.md section 1.1): agent key that cannot withdraw, cloid 128-bit hex, IOC limit at mid +/- 0.5 %,
5 significant figures, $10 minimum, hourly funding, 1,200 weight a minute per IP, unified account, testnet.

**Binance USD-M futures**
- Auth: API key with HMAC-SHA256 or RSA (PKCS#8) signature, `timestamp` and `recvWindow` (default 5,000 ms); a timestamp more than 1 s ahead
  of the server is refused ([Binance general info](https://developers.binance.com/docs/derivatives/coin-margined-futures/general-info), COIN-M page; confirm Ed25519 for USD-M).
- Precision: per symbol from `exchangeInfo` filters (tick size, step size, minimum notional): read, never hard-code.
- Orders: LIMIT, MARKET, STOP, STOP_MARKET, TAKE_PROFIT(_MARKET), TRAILING_STOP_MARKET; TIF GTC, IOC, FOK, GTX (post-only), GTD, RPI;
  self-trade prevention EXPIRE_TAKER/EXPIRE_BOTH/EXPIRE_MAKER (default EXPIRE_MAKER); conditional orders also exist as a separate Algo endpoint ([New Order](https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api)).
- Client id: `newClientOrderId` `^[\.A-Z\:/a-z0-9_-]{1,36}$`, unique **among open orders** only (V02).
- Rate limits: per-IP request weight and per-account order counts, values in `exchangeInfo.rateLimits`; 429 then a 418 IP ban from 2 minutes to
  3 days for repeat offenders; HTTP 503 "Unknown error" may mean the order went through: look it up before retrying.
- Funding: 8 h at 00/08/16 UTC by default; some symbols 4 h; 1 h after a settlement at the cap or floor (venue_profiles.py:52-55, verified there).
- Account: single-asset or multi-asset margin; portfolio margin is a separate API. One-way vs hedge position mode must be fixed and checked at start.
- Keys: trading only, withdrawals off, IP allow-list to the server's fixed address (confirm Binance's current rules for keys without one).
- Transport: REST for orders; WebSocket user-data stream for fills (listen key) and market data.
- Testnet: COIN-M demo at `demo-dapi.binance.com`; USD-M equivalent to confirm.
- Jurisdiction: Binance.com terms and the Indonesian position to be read by counsel; the live API does not resolve from the PC (V01, V04).

**OKX (v5)**
- Auth: key + secret + passphrase, HMAC signature headers; demo trading environment exists (confirm the header and URL in the account).
- Account: four modes, Spot, Futures, Multi-currency margin, Portfolio margin, changeable only in the web or app; position mode `net` or
  `long/short` (switch needs no open positions or orders); every order names `tdMode` (`cash`, `cross`, `isolated`) ([OKX](https://www.okx.com/docs-v5/trick_en)).
- Precision: from `GET /api/v5/public/instruments` (tick, lot, minimum, **contract value**: swaps are sized in contracts, so APEX's coin
  quantities need a conversion); tick changes are pushed on the `instruments` channel.
- Client id: `clOrdId` at most 32 alphanumeric characters, case-sensitive, unique among pending orders only (V02).
- Keys: keys with trade or withdraw permission that are not bound to an IP are deleted after 14 days of inactivity; up to 20 IPs a key;
  create keys under the sub-account that trades ([OKX API FAQ](https://www.okx.com/help/api-faq)).
- Rate limits: per endpoint and scope ("do not assume all endpoints share the same allowance", same FAQ): read per endpoint.
- Funding: 8 h default, confirm per instrument (venue_profiles.py:56-57, unverified). OKX serves about three months of funding history (venues.py:4).
- Jurisdiction: does not resolve from the PC (V01).

**Bybit (v5)**
- Orders: `category` linear, inverse, spot, option; `orderType` Limit or Market (a market order is converted to an IOC limit within a
  slippage band and cancelled if nothing rests inside it); TIF GTC, IOC, FOK, PostOnly, RPI; `reduceOnly`, `closeOnTrigger`,
  `slippageTolerance` (TickSize or Percent), `smpType` ([create order](https://bybit-exchange.github.io/docs/v5/order/create-order)).
- Client id: `orderLinkId` up to 36 characters (letters, digits, dash, underscore: APEX's hex ids fit), "always unique", scope not stated (V02).
- Rate limits: 600 requests per 5 s per IP (403 "access too frequent", stop all sessions at least 10 minutes); create order 10 a second per
  UID on linear, `retCode 10006` on breach, `X-Bapi-Limit-*` headers ([rate limit](https://bybit-exchange.github.io/docs/v5/rate-limit)).
- Account: Unified Trading Account; portfolio margin optional (confirm). Keys: withdraw off; IP binding and key expiry to confirm in the account.
- Testnet and demo trading exist (confirm URLs). Funding 8 h default, some shorter (unverified in venue_profiles).
- Counterparty: Bybit lost about $1.5 billion in February 2025 to a theft the FBI attributed to Lazarus ([TechTarget](https://www.techtarget.com/searchsecurity/news/366619872/FBI-Lazarus-Group-behind-15-billion-ByBit-heist)).
- Jurisdiction: does not resolve from the PC (V01).

**Deribit**
- Auth: client credentials or signed requests over JSON-RPC (HTTP and WebSocket); confirm in the account.
- Rate limits: credits per sub-account; non-matching requests 500 credits each from a 50,000 pool refilled at 10,000 a second (about 20 a
  second, bursts of about 100); matching-engine requests by 7-day volume tier, from 5 a second (20 burst) up to $1M to 30 a second (100
  burst) over $25M; out of credits returns `too_many_requests` (10028) **and the session is terminated** ([Deribit rate limits](https://docs.deribit.com/articles/rate-limits)).
- Fees and funding: V09. Options expire and settle at 08:00 UTC. BTC/ETH perpetuals are inverse (coin-margined); USDC linear contracts also exist.
- Client id: `label` is a free tag (confirm length and whether any dedupe exists; assume none).
- Testnet: test.deribit.com (confirm). Entity: Deribit is owned by Coinbase (August 2025); Deribit FZE holds Dubai VARA licences, and its
  Dubai derivatives business is limited to qualified and institutional investors ([Finance Magnates](https://www.financemagnates.com/cryptocurrency/exchange/deribit-to-route-most-spot-orders-to-coinbase-under-new-dubai-licence/)).
  Which entity serves a BVI or Indonesian client: counsel.

**Polymarket**
- Auth: two levels. L2 requests carry `POLY_ADDRESS`, `POLY_API_KEY`, `POLY_PASSPHRASE`, `POLY_SIGNATURE` (HMAC-SHA256 of timestamp,
  method, path and body) and `POLY_TIMESTAMP`; orders themselves are signed by the account's signer and settle on Polygon ([orders](https://docs.polymarket.com/cn/trading/orders/overview.md), [trading](https://docs.polymarket.com/trading/overview.md)).
- Orders: GTC (expiration 0) and GTD; FOK/FAK and tick sizes per market to read from the API. Order ids are server-assigned: idempotency
  must come from the signed order itself (salt) and a lookup before any resend.
- Dead-man: heartbeat every 5 s; with none accepted for 10 s the server queues a cancel of all open orders (best effort), and the timeout
  stays armed after the client stops. A useful kill path, and a trap: a PC pause cancels every resting order.
- Custody: the signer's key controls the funds (no "withdrawals off"): a dedicated wallet with only the allotted capital.
- Jurisdiction: IP geoblock with blocked and close-only lists (V11). The repo's rule: not worked around (HL_EDGE 17).

**Kalshi**
- Auth: `KALSHI-ACCESS-KEY`, an RSA-PSS signature of the request, and a millisecond timestamp ([create order](https://docs.kalshi.com/api-reference/orders/create-order)).
- Orders: limit or market; TIF fill_or_kill, good_till_canceled, immediate_or_cancel; prices as integer cents 1-99 or fixed-point dollar
  strings; `post_only`, `reduce_only`, `self_trade_prevention_type`; optional `client_order_id` (uniqueness not stated).
- Rate limits: not on that page (confirm). A demo environment exists (confirm URL).
- Jurisdiction: conflicting official statements (V11).

**pump.fun (Solana)**
- No exchange API: trades are Solana transactions against the bonding-curve program, and against PumpSwap after graduation. Fees: 1.25 %
  before graduation (0.95 % protocol, 0.30 % creator); on PumpSwap from 1.25 % (0-420 SOL market cap) down to 0.30 % (98k SOL and up) ([pump.fun help](https://intercom.help/pumpfun-web/en/articles/11002413-transaction-fees-on-pump-fun)).
- Keys: a hot Solana keypair **is** the funds; no withdrawal-off or IP allow-list exists. Priority fees, failed transactions and MEV are
  costs; idempotency comes from the transaction signature (a resent signed transaction cannot execute twice; a re-signed one can).
- No registered strategy uses it (meme_perps, HL_EDGE 117, failed in development on Hyperliquid perps). Recommendation: do not build.

**IC Markets (MT5, read-only by the owner's rule)**
- Access: the `MetaTrader5` Python package talks to a running terminal (`mt5.initialize()`, then requests go "from the terminal to the
  trade server"); `order_send` takes action, magic, symbol, volume in lots, price, deviation in points, type, `type_filling`, `type_time`,
  comment; success is `retcode` 10009; no idempotency is documented ([MQL5 docs](https://mql5.com/en/docs/python_metatrader5/mt5ordersend_py)).
  A request id is returned but not explained. Tag every order with a magic number and a comment carrying APEX's id, and look up history before any resend.
- Costs and carry: commission 3.5 a lot a side, swap per lot long and short, triple swap Wednesday, rollover 17:00 New York (venue_profiles.py:62-67).
- Entity: Raw Trading Ltd, trading as IC Markets Global, is a Securities Dealer licensee of the Seychelles FSA ([FSA register](https://fsaseychelles.sc/search-business/raw-trading-ltd)). Indonesia's
  derivatives supervision moved to OJK and Bank Indonesia (FX derivatives) in January 2025 (OJK release above). Counsel for the entity.
- Read-only stays: `apex/venues.py:142-173` calls no order function.

### 3.2 Which strategies would use which venue

| Venue | Strategies (HL_EDGE) | State | What it needs first |
|---|---|---|---|
| Binance | the live carry's funding signal (hl_shadow `binance_carry`, sections 5-6, 119, 132); `cross_venue` 270 (replication, `funding_gap`, `routing_gain`); `funding_exits` 287; most research data (data.binance.vision) | signal read from day-late archives; 270/287 never run | read-only live data from a reachable host (V04); counsel (V01) |
| Bybit | 270 `funding_gap` legs (Binance-Bybit, Bybit-Hyperliquid), 287 | no data: DNS | data from the server; the strategy's verdict before any order code |
| OKX | 270 `replication` | no data: DNS | same |
| Deribit | `vol_premium` 118 (Black-Scholes proxy on Binance BVOL; failed: drawdown 22.3 %, Monte Carlo 95th percentile 50 %); `options_ql` pricing; a tail-hedge put on the book (not registered) | no data from the PC | nothing until a new registration; its pass would only justify data |
| Polymarket / Kalshi | none registered; Hyperliquid's own outcome markets carry `outcome_taker` (70), `outcome_fair` (127), `outcome_basis` (114) | blocked by rule | counsel; then a cross-venue same-question study |
| pump.fun | none (meme_perps 117 failed on HL perps) | paper only (venue_profiles.py:68-69) | do not build |
| IC Markets | `cfd_trend` (270), `per_market` (271); possible hedge of builder commodity legs while markets are open (not registered) | read-only download; not run | MT5 open on the PC; the verdict |
| Intafaced | treasury reading (INTAFACED_APEX R2), later allotment (R3) | nothing built | section 3.5 |

### 3.3 Adapter architecture inside APEX: one OMS spine, per-venue adapters, shared risk

```
targets (pure)  ->  desk/risk.review  ->  Executioner.plan (one spine)  ->  order_gate  ->  VenueAdapter[venue]  ->  venue
                                                |                               |                  |
                                     sent-record (durable, before send)   shared risk book   reconcile[venue] -> ledger
```

- `apex/venue_profiles.py` stays the one place for facts, with new fields: contract unit (coin, contract of `ctVal`, inverse USD), margin
  currency, carry kind (DISCRETE / CONTINUOUS / SWAP / EXPIRY), client-id codec (alphabet, length, uniqueness scope: open-only, account,
  none), TIF set, rate-limit model (weight per IP, orders per account, credits), minimum notional source, testnet URL, key policy (withdraw
  off, IP allow-list, expiry), and `verified` URLs per field. Every adapter reads its constraints from here and a test checks the codec
  against each profile (an id that OKX would refuse fails CI).
- `apex/venues.py` stays the read-only research downloader. Order adapters live apart (`apex/desk/venues/<name>.py`), each implementing
  today's `Venue` ABC (`account`, `mids`, `tradable`, `submit`, `submit_many`, `refresh`, desk/execution.py:135-164) plus what the second
  venue forces: `instrument(sym)` (tick, lot, minimum, contract value, from the venue), `lookup(client_id)`, `open_orders()`, `fills(since)`,
  `cancel(client_id)`, `client_id(cycle, coin, leg)` (the venue's codec of the spine's id), `funding_clock(sym)`, and `health()`.
- `apex/desk/execution.py` remains the single planner: reductions first, deterministic ids from the cycle, price band, slicing. The spine owns
  the sent-record (today only mainnet has one, `state/mainnet/sent_cloids.jsonl`) and the rule "unknown outcome: look up, never resend".
- Shared risk: per-venue account limits (gross, coin, margin use against the venue's own model) **and** a cross-venue book: net exposure per
  asset across venues (no netting assumed between venues: each leg's margin stands alone), a venue concentration cap, a venue-health state
  (up, degraded, halted) that blocks openings on that venue and allows reductions, and one HALT/FLATTEN that fans out to every venue.
- Each adapter ships with a fake venue for the deterministic simulation harness (as `tests/fake_hyperliquid.py`) that implements the
  venue's documented rejections, including the duplicate-id answer from V02, and runs paper, then testnet or demo, then a capped live key.

**Order of build, by value:**
1. Binance public data, read-only, on the server (V04). Value: the carry's timing; also unblocks 270/287 data. Effort S.
2. Bybit and OKX public data on the server (270, 287). Effort S. Only after counsel (V01).
3. The OMS spine changes that every venue needs: id codec, durable sent-record, lookup-before-resend, `instrument()`, venue health (V02). Effort M.
4. An emergency-hedge adapter on one CEX, BTC/ETH perps only, owner-armed, capped (V06). Effort M.
5. Funding-gap execution on two venues, only if 270/287 pass their registered gates. Effort L.
6. Intafaced as a client, after its C1 is closed (3.5). Effort M.
7. Deribit, IC Markets, Polymarket/Kalshi only behind a passed registration and counsel's answer; pump.fun not at all.

### 3.4 Jurisdiction and entity facts per venue (facts only; get counsel)

- Owner resident in Bali, Indonesia; entities Phantom Capital Holdings and a planned BVI restructure (owner's brief). Which entity holds which
  venue account is not written anywhere in the repo (INTAFACED_APEX L1).
- Indonesia: crypto-asset and capital-market derivatives supervision passed from Bappebti to OJK, FX derivatives to Bank Indonesia, on
  2025-01-10 (OJK release). Final income tax on crypto sales raised to 0.21 % through domestic platforms and 1 % through foreign ones from
  2025-08-01, with crypto transfers exempt from VAT (PMK 50/2025, [KPMG](https://kpmg.com/us/en/taxnewsflash/news/2025/11/tnf-indonesia-updated-tax-rates-for-cryptoasset-transactions.html)).
  How that applies to perps on a foreign DEX, and who withholds, is for a tax adviser. Unlicensed exchange sites are blocked at the
  regulator's request (V01).
- BVI: the Virtual Assets Service Providers Act came fully into force on 2023-02-01; its services are defined as acts "on behalf of another
  person" ([Ogier](https://ogier.com/publications/british-virgin-islands-enacts-new-virtual-assets-service-providers-act)), so a company trading
  only its own capital looks outside it, which the article does not state; a fund taking outside money is a different question (SIBA, mutual funds). Counsel.
- Hyperliquid's terms: not read first-hand by any review (INTAFACED_APEX section 3); secondary sources list the US and Ontario. Counsel must read them.
- Polymarket, Kalshi: V11. Deribit: Dubai VARA (above). IC Markets Global: Seychelles FSA (above). Binance, OKX, Bybit terms: to be read first-hand.

### 3.5 Intafaced: what it needs from APEX as a client, and what its open C1 means for APEX

From the read-only Intafaced exchange audit (`/home/claude/review/INTAFACED_EXCHANGE_AUDIT.md`, 2026-11-21) and docs/INTAFACED_APEX.md:

What APEX must implement to be a trading client: the REST API at `/api/v1/*` through svc-edge with scopes `trade:read`/`trade:write`;
`clientOrderId` required, at most 64 characters (APEX's 34 fit); amounts as decimal strings, so the adapter converts at the boundary with
`Decimal` from the venue's grid, never `str(float)`; **a rejection is HTTP 200 with `accepted:false`**, so `Fill.ok` must come from the body,
not the status; signed requests always (signing is optional per key there, M4); and its own pacing (one rate-limit bucket, no order-weight
governor there, L4). A duplicate `clientOrderId` returns the existing row: the one venue in this list with real idempotency. For treasury
work (R2) APEX needs a read-only machine role that does not exist yet (INTAFACED_APEX 2.2) and reconciles from ledger balances.

What C1 means for APEX ("Unfunded orders can reach the book": svc-fix and svc-execution post to the engine without a ledger hold, the
engine assumes orders arrive funded, and svc-trade then refuses to settle the unfunded side with `trade.order_not_found`):
1. **Phantom fills.** APEX's funded order can match an unfunded one; the fill prints, APEX's fill feed shows it, and settlement never comes.
   If APEX hedges that fill on Hyperliquid, the hedge is real and the fill is not: an open position with nothing against it.
2. **Late or missing fills.** No outbox (M1) and no atomic rollback (H2): a fill can stay unannounced until the engine restarts.
3. **Self-trade.** Self-trade prevention matches only by `accountId` (M6), so an APEX account and an Intafaced house or market-maker account
   of the same owner can trade with each other: a wash trade and the conflict INTAFACED_APEX flags as C2/C3.
4. **APEX as the source of C1.** Wired in-platform as a `TradeAdapter` through svc-execution, APEX's own baskets would take the unfunded
   path. The audit's line stands: "APEX must never call svc-matching directly."

Gate before APEX sends one order there: C1 fixed (every submit through svc-trade's hold, engine verifying a funding proof), the conservation
property test across engine, trade and ledger, H1/H2 closed, and the C1-C7 conflict items of INTAFACED_APEX answered. Until then the
adapter settles nothing on the fill event: a position counts only when the ledger balance shows it.

## 4. Section 10: the blind spots

### 4.1 A 2022-style crash or a crypto-wide funding flip, every strategy at once (synthetic)

Book: today's `stack_core` weights as `apex/stress_committee.build_book` builds them from the snapshot (testnet 51 legs, gross 4.31, net
-0.66, carry at 4.99x; pilot gross 1.68, net -0.15, 27 legs at the 5 % cap). Paths are synthetic, fixed before running, and run with the
V05 fix applied in a scratch copy (only `edge_reversal_30d` on the testnet book differs without it). Losses are shares of equity; negative is a gain.

| Scenario (synthetic) | Testnet copy (25 % / 8 %, 5x carry) | Pilot (10 % / 3 %, 3x carry) |
|---|---|---|
| `crash2022_daily`: 40 days, majors -20 % slide, LUNA-type day (majors -15 %, alts -30 %, gap), relief rally, FTX-type two days (majors -20 %, alts -35 %), bleed; funding flips negative crypto-wide | **gain 27.8 %**; 16 exchange stops left unfilled past their limit on the gap | gain 1.7 % (9.8 % with stops on) |
| `crash2022_dispersion`: the same, and the carry shorts squeeze +40 % in two days of the rally while the longs fall 10 % | loss 2.2 %; day stop at the squeeze day (daily steps: 18.8 % that day, so overshoot is a step artefact) | loss 6.5 % |
| `crash2022_all_correlated`: dispersion plus the weekend legs losing 1 % a day | loss 3.5 % | loss 7.7 % |
| `squeeze48h` hourly: shorts +40 %, longs -10 % over 48 hours | **loss 9.85 %**, day stop at hour 4 | loss 3.7 %, day stop at hour 4 |
| `funding_flip_wide_7d`: every coin -0.05 %/h for 7 days, prices flat (under the 0.1 %/h funding stop) | loss 4.4 % | loss 0.4 % |
| `edge_reversal_30d`: every leg 1 % a day against its side and 0.02 %/h funding against | **loss 25.1 %, flat on day 11** | loss 10.6 %, flat on day 4 |

Reading: the book is long low-funding and short high-funding coins, net short, so a market-wide crash pays it; a crypto-wide funding flip
costs little because longs receive what shorts pay. What kills it is **dispersion against the carry** (crowded shorts squeezing while longs
fall) and **the edge reversing**. Gaps blow through exchange stops (16 unfilled on the LUNA-type day), so the stops do not bound a gap. With
the testnet limits, the multiplier sets the speed, not the size: edge reversal costs 21.9 % (no stop in 30 days) at 1x, 25.0 % on day 19
at 3x, 25.1 % on day 11 at 5x. The committee's own hourly shocks (reports/stress_committee_20261121T011026Z.md) agree: short squeeze 9.6 % /
3.3 %, ADL squeeze 14.1 % / 5.2 %. Caveat from the codex finding E01: the committee's outage path drops funding during an outage; none of
these paths has an outage.

### 4.2 Hyperliquid itself fails

| Failure | 2025 precedent | What APEX does today | Gap |
|---|---|---|---|
| API/front-end outage | 2025-07-29, about 37 minutes, traders could not close ([The Block](https://www.theblock.co/post/364798/hyperliquid-outage-api-traffic-spike-not-hack-vulnerability-exploit)); Hyperliquid later reimbursed about $2M (headline, [Cointelegraph](https://cointelegraph.com/news/hyperliquid-reimburses-2m-crypto-traders-outage)) | orders fail and are retried next look; resting exchange stops (if on) are on-chain | no other venue to hedge (V06); no "venue halted" state |
| Market manipulation, HLP loss | JELLY 2025-03-26: HLP took a short with about $12M unrealised loss; validators froze and delisted; users not flagged made whole by the Foundation ([The Block](https://www.theblock.co/post/348314/hyperliquid-delists-jellyjelly-memecoin-amid-whale-manipulation-fiasco)). ETH whale 2025-03-12: HLP lost about $4M; max leverage cut to 40x BTC, 25x ETH ([The Block](https://www.theblock.co/news/markets/2025-03-12-hype-drop-hlp-vault-loss-hyperliquid-whale-liquidation-345866)). POPCAT 2025-11-12: $4.9M HLP loss ([The Block](https://www.theblock.co/news/defi/2025-11-12-hyperliquid-pauses-deposits-withdrawals-popcat-trading-scheme-speculation-378606)) | nothing specific; the 5 % pilot cap bounds a single coin | small-cap universe unfiltered (V07); a validator-set settlement price is not a scenario |
| Oracle / mark manipulation | XPL pre-market hyperp about 2.5x, over $17M liquidated, ADL within minutes; new cap: mark at most 10x the 8-hour EMA, external perp prices in the mark ([The Block](https://www.theblock.co/amp/post/368486/hyperliquid-new-safeguards-following-whale-driven-xpl-pre-market-liquidations)) | stops trigger on the mark (exch_stops.py:10-11), so a manipulated mark fires them; committee `oracle_deviation`: 10.3 % testnet, 0.1 % pilot | no filter on hyperps or listing age |
| Bridge or withdrawal freeze | bridge withdrawals need more than 2/3 of staking power, have a dispute period, and the bridge can be locked by 2/3 of validators' cold keys ([community docs](https://hyperliquid-co.gitbook.io/community-docs/architecture/hypercore/bridge)); deposits and withdrawals paused 2025-11-12 | nothing; APEX never moves funds | all capital and all USDC on one chain: sweep the excess out (V06) |
| Validator outage / chain halt | (none read for 2025) | loops fail; resting stops cannot trigger on a halted chain | as above; exchange stops are not a halt defence |
| ADL | first cross-margin ADL in over two years in October 2025; profitable positions ranked by profit, leverage and size ([wublock](https://wublock.substack.com/p/hyperliquid-activates-cross-margin)) | `apex/adl.py` alerts only, with an unverified formula (adl.py:8, 19, 30-32); the next pass re-trades ADL'd legs back to target | the re-hedge pays crash spreads; the ranking formula should be replaced by the documented one |

### 4.3 Key compromise

| Holder | Can do | Cannot do | How fast we notice today |
|---|---|---|---|
| Mainnet agent key | any order, cancel, leverage change on the account **and its sub-accounts**; `agentSendAsset` between the account's own dexes and spot; `cDeposit2` into staking (V13); drain value through thin markets against the attacker's own orders | withdraw, send to another address (Hyperliquid docs) | without cloids, no foreign-fill HALT (V03); the 3 % day stop at the next 5-minute look plus 20 s; then a FLATTEN that fights the attacker until the owner revokes the agent |
| Testnet agent key | the same on demo money | nothing real | same checks on the testnet copy |
| App owner token | every control: arm mainnet (the phrase `ARM MAINNET $<cap>` is a typed confirmation, not a second factor, mainnet.py:265-266), approve shares, switch runners, gear 1-5, HALT/FLATTEN, add viewers, run listed jobs including `git_push` and `pip install` jobs (controls.py:337-414) | raise the cap above $5,000 or change stop limits (set_config, mainnet.py:227-257; readiness `limits`, :567) | the audit log (state/app/audit.jsonl) records each call; nothing alerts on it |
| Viewer link | read every page with addresses masked; no posts (remote.py:7-10) | controls | links never expire (remote.py:87); the codex finding (owner answers cached in browser storage and shown to a later viewer) is the app workstream's to confirm |
| The PC | everything above together, plus `run.ps1` keys, the app token, and the owner's main wallet if it is in a browser on that PC (then withdrawals: total loss) | | the dead-man (if the intruder does not cancel it, V08) |
| The ntfy topic | read alerts, post fake ones, cancel the dead-man (V08) | | not detectable |

### 4.4 Human error

- **Wrong runner name.** App: refused unless one of `TESTNET_RUNNERS` (controls.py:241-245). By hand in `state/testnet/runner.txt`: the
  keepalive does not start the copy (scripts/keepalive.ps1:89-94), which fails closed but leaves the testnet positions unmanaged until
  someone notices. Mainnet: an unknown runner raises (mainnet.py:759-760), readiness fails and the loop disarms with an alert. `runner.txt`
  has been switched 8 times since 2026-11-15 (its backups in state/testnet): each switch fragments the forward record.
- **Wrong multiplier.** Gear: app limits 1-5 and "the copy reads anything else as 1" (controls.py:103-114). Carry multipliers are code
  constants (`CORE_CARRY_MULT`, `MAINNET_CORE_CARRY_MULT = 3.0`, mainnet.py:740). Cap: set_config refuses above $5,000; a hand-edited
  `config.json` with a looser `max_dd`, `max_day` or cap fails readiness `limits` (mainnet.py:567) and the armed loop disarms (:1353-1360).
- **Viewer link shared.** Read-only, revocable, never expiring: anyone holding it sees positions, P&L and strategies. Add an expiry and a
  last-used line per link.
- **Hand-edited files.** An unreadable `risk.json` counts as tripped (GROUND_TRUTH section 4); targets are written whole-or-nothing and
  clipped by `desk/risk.review`. Not guarded: a hand edit that is valid but wrong (a weight, a cap within range) is taken as the owner's.
- **Withdrawals.** Moving money out reads as a loss and trips the stops unless `risk.json` is reset (mainnet.py:10-11): an easy mistake in a hurry.

### 4.5 Model decay

How we would know: today only through P&L, via the drawdown throttle and stops; statistically a 1.34 Sharpe takes about 550 days of live
data to separate from zero at 95 %; the committee's CUSUM and sup-F tests are research-only. How fast capital comes out (synthetic
`edge_reversal_30d`): pilot flat at day 4 (10.6 % lost); testnet throttled down from day 1 (exposure 39 % by day 3, 20 % by day 5) and flat at
day 11 (25.1 % lost). The faster signal is the carry's own income (V10): funding Sharpe 11.86 against price 0.73 in the committee's
decomposition, so a funding-captured-versus-expected monitor can say "the edge has stopped" in weeks.

### 4.6 Regulation, tax, accounting, legal entity per venue

Facts are in 3.4 and in V01/V11. Accounting: APEX's ledger and runners use floats (GROUND_TRUTH 0.2), keep no tax lots and no per-trade
cost basis per jurisdiction, and Hyperliquid's unified account gives no history of spot USDC (`equity_change` UNKNOWN, ledger_recon.py:21).
A tax return or an auditor's reconciliation needs a per-fill export with fees and funding in Decimal, by entity. Counsel and a tax adviser
in Indonesia and the BVI before the deployment scales.

### 4.7 What the 2026-11-20/21 reviews did not look at

- Any venue but Hyperliquid, and Hyperliquid itself as a counterparty (its incident history, validator discretion, the bridge).
- Whether the idempotency premise holds (DST assumed both answers, DST_FINDINGS:121); the per-venue id rules (V02).
- Key lifecycle: agent expiry (180 days at most, INTAFACED_APEX section 3), revocation, sub-account scope, where the main wallet lives (V03).
- The alert channel's own security (V08); viewer-link expiry.
- Legal, tax and entity questions; the DNS workaround (V01).
- The carry's dependency on a venue APEX does not trade and cannot reach live (V04).
- The DST harness's own gaps: no signing, no builder dex, weekend fade not run, `margin_modes` empty (DST_FINDINGS:127-136).
- Intafaced as a counterparty (3.5).

### 4.8 Not thought of yet

- **USDC itself:** all margin is USDC; a depeg or a freeze by the issuer is not a scenario.
- **Builder (HIP-3) deployers:** the weekend fade trades `xyz` markets whose deployer sets the oracle, leverage and margin mode (INTAFACED_APEX
  section 3); a deployer halting or mispricing a market is not a scenario.
- **Polymarket-style heartbeat lessons for APEX:** Hyperliquid's resting stops are APEX's only off-PC protection; a cancel-on-disconnect
  would be the opposite and must never be enabled by a library default.
- **The address-based action limit** on Hyperliquid (one action per USDC traded plus a 10,000 buffer, INTAFACED_APEX section 3) for a fresh,
  small sub-account sending tens of orders an hour plus cancels.
- **One person** holds every key, every control and every decision; nothing in the repo says what happens if the owner is unreachable for a week.
- **Data from blocked venues bought or relayed** (a paid feed, the server) carries the same legal question as trading there (V01).

## 5. Could not verify here (owner's PC)

| Check | Command |
|---|---|
| Is the filter or a flaky resolver behind the HL and exchange failures | `docs/audit/pending_fixes/V01.md`, "PC check" |
| The full committee with history, after V05 | `python -m apex.stress_committee run` (needs `data/hl`, `data/universe`, `data/lab`, the tape) |
| The synthetic scenarios on the live state | `python docs/audit/parts/venues_blindspots_stress.py` (with V05 applied) |
| The venue profiles table | `python -m apex.venue_profiles` |
| Cross-venue data (only after counsel) | `python -m apex.venues bybit` / `okx` / `mt5` (MT5 terminal open) |
| Hyperliquid's answer to a repeated cloid (an order: the owner's go) | testnet, one $10 IOC sent twice with one cloid, then `orderStatus` by cloid |
| The agent's expiry and which accounts it covers | app.hyperliquid.xyz, API page, from the main wallet |
| Where the main wallet key lives | the owner |
| Whether the ntfy topic appears in any viewer-reachable answer | app workstream; `rg -n "topic" apex/app` |

## 6. Seen elsewhere

- docs/GROUND_TRUTH.md section 8 asks which runner the pilot follows: `state/mainnet/config.json` says `stack_core`, with exchange stops on,
  by weight, leg loss 0.005 (snapshot). GROUND_TRUTH section 4 still says exchange stops are off by default (true of the code default only).
- The committee report's `outage_crash` and `perfect_storm` rows show gains (-7.8 %, -14.1 % on the testnet book): consistent with codex E01.
- The testnet throttle (zero at 25 % drawdown) and the 25 % stop coincide, so a slow decay is cut almost to nothing before the stop fires;
  the loss still reaches about 25 %.
- App jobs reachable with the owner token include `git_push` and two `pip install` jobs (controls.py:397-405): a supply-chain path from a stolen token.
- `apex/venues.py` serves only symbols listed today (its docstring says so): `cross_venue` inherits survivorship that the Binance archive does not have.

# APEX and Intafaced together: what exists, what is missing, the plan (2026-11-17)

Asked by the owner: design the systems that sit on top of the Intafaced hybrid DEX and the wider platform, so APEX can run treasury and trading between Intafaced, Hyperliquid and other venues, and so we are prepared for launch. Verify claims against code; the owner has said the app is fully built: check it.

This is research and a plan. Nothing was built or changed in the Intafaced repo, and nothing live was changed. Sources: the Intafaced monorepo at `origin/main` commit `133b2a249` (2026-11-17 06:29 UTC), read from a read-only snapshot by three independent readers (trading path, money and custody, readiness and deployment); Hyperliquid's official documentation fetched 2026-11-17; and APEX's own records (`docs/ARCHITECTURE_REVIEW.md`, `docs/HL_EDGE.md`). `path:line` references are into the Intafaced repo unless they start with `apex/` or `docs/`.

## 1. The answer

1. **Intafaced is not fully built by its own records, and nothing in it routes to Hyperliquid yet.** The code base is large and serious (26 services, about 2.4 million lines of TypeScript including tests, a real double-entry ledger). But the Hyperliquid client is testnet-only and no service imports it; the trading service talks only to a simulator; every fee, limit and provider value is blank and refuses; nothing has ever been deployed; and the repo's own acceptance baseline shows 499 of 1,607 journey steps failing. Section 2 has the evidence.
2. **At launch the platform holds no customer funds and takes no market position.** The launch model is self-custody: the customer's wallet (or an agent key the customer approved) signs, Hyperliquid matches, and the platform earns a builder fee per fill. So at launch there is no platform exposure for APEX to hedge and no own book to make markets on. Those mechanics exist in code but sit behind the custody switch, which is off.
3. **So the first job APEX has for Intafaced is treasury, not trading against the platform's flow:** account for the builder-fee income, keep it reconciled, hold it safely, and put the part the owner chooses to work in strategies that have passed their forward tests, on a separate account.
4. **APEX and customer flow must be kept apart by construction.** The platform earns on customers' orders and APEX trades the same venue. Section 6 lists each conflict as its own item for the owner and counsel. Nothing in the plan lets APEX see an individual customer order before it trades.
5. **No rewrite into Rust, for either system, before launch.** For APEX the measured reason is in `docs/ARCHITECTURE_REVIEW.md`. For Intafaced the components where language could matter (the matching engine, the WebSocket fan-out, FIX) are not on the launch path, because launch liquidity is Hyperliquid's. Section 8.

## 2. What exists in Intafaced (verified in code)

### 2.1 Trading side

| Piece | State | Evidence |
|---|---|---|
| Venue plane (the launch model): preview, prepare, submit; customer wallet signs; venue matches; ledger posts only the builder fee | Real code, connected only to a simulator | `services/svc-trade/src/venue/user-venue-rest.ts:539,566,633`; `user-venue-door.ts:68,1067,1174,1410`; `builder-fee/builder-fee-poster.ts:5-9` |
| Hyperliquid client (`packages/venue-hyperliquid`): own msgpack and EIP-712 signing checked against the Python SDK vectors; order, cancel by cloid, leverage, withdraw, approve builder fee, approve agent | Real, testnet only, **imported by no service**; REST only, no WebSocket; conformance script run by hand, no recorded result | `src/signing.ts:22,31-44`; `src/venue.ts:64,381-405`; `src/not-offered.ts:14-27`; `tooling/ci/fixtures/journey-touch-named-reach.json:430`; `scripts/live-conformance.ts:2` |
| What svc-trade can connect to | `HttpUserVenue`, which speaks the simulator's wire; `TRADE_USER_VENUE_URL` blank by default and set only by the local test stack | `services/svc-trade/src/venue/http-user-venue.ts:47-49`; `env.ts:22`; `tooling/scripts/local-stack-services/trade.mjs:252-254` |
| Who signs | The customer's wallet, a device session key (8 hours, trade-only), or an Intafaced-held agent key derived from one seed and capped | `packages/venue-contracts/src/user-venue.ts:14-20`; `svc-trade/src/venue/session-key.ts:13-27`; `agent-key.ts:5-13` |
| Builder fee | Attached per order from owner values; blank values refuse (`builder_fee_not_published`) | `svc-trade/src/env.ts:27-30`; `user-venue-door.ts:65-67,922` |
| Own order book (`svc-matching`, about 18,900 source lines) | Real engine, **off at launch**: it boots only with the custody layer on | `packages/ledger-client/src/custody-layer.ts:87-97`; `docker-compose.apps.yml:195,521,642` |
| `svc-dex` | Quotes only; placing an order refuses `dex.order.not_placed` | `services/svc-dex/src/router.ts:53` |
| `svc-execution` (OMS, market making, arbitrage helpers) | Real adapters for Binance, Bybit and OKX spot with operator keys; venue list blank; no Hyperliquid | `services/svc-execution/src/venue-adapters.ts:4-5`; `docker-compose.apps.yml:1615` |
| House on the other side of a customer | Three paths, all custodial and default-off: a post-only market-maker seed account, futures opened at mark while matched trading is off, a token buyback | `svc-trade/src/mm/fill-account.ts:4-15`; `futures/position-service.ts:1498-1516`; `spot/trade-service.ts:1207` |
| HIP-3 builder-deployed markets | Not touched by the adapter; modelled only in the simulator; an ADR bans HIP-3 and HyperEVM as the protocol home until a new decision | `packages/venue-hyperliquid/src/core.ts:257`; `docs/adr/2026-09-03-protocol-rails-until-intachain.md:17-20` |
| Trading risk controls | Enforced: fat-finger, 10x leverage ceiling, halt and reduce-only modes, agent cap, edge kill switches. Blank and refusing: price band, open-order cap, slippage and spread limits | `svc-trade/src/admin/risk.ts:290-366`; `env.ts:357-359,622`; `venue/user-venue-door.ts:396-402` |

### 2.2 Money side

| Piece | State | Evidence |
|---|---|---|
| Ledger | Real: double entry, hash-chained, zero-sum per asset, reconciliation that freezes on a failed proof, two-operator unfreeze; 116 + 49 test files | `services/svc-ledger/src/ledger/postgres-ledger.ts:142`; `reconcile.ts:12-33`; `freeze.ts:84-90` |
| Custody layer | **Off for launch**: with it off the ledger refuses any post touching a customer account | `packages/ledger-client/src/custody-layer.ts:68-73`; `services/svc-ledger/src/service.ts:187` |
| Launch money model | Funds sit in the customer's wallet and venue account. The governing ADR is still marked "Proposed" | `docs/adr/2026-11-10-launch-money-model.md:3,7-11` |
| Platform-owned accounts | Fee income per module (`fees:builder`, `fees:trade`, `fees:pay`, `fees:p2p`, `fees:bank`), insurance fund, market-maker inventory, treasury wallets, own-funds places, builder-fee receivable. No omnibus account type | `packages/ledger-client/src/accounts.ts:196-466` |
| Fees | A closed map of every fee to its ledger account exists. **Every value is blank and refuses.** Payment fees can be booked as earned but have no production caller to collect them | `packages/ledger-client/src/recipes/fee-revenue-map.ts:44-300`; `services/svc-ledger/src/caller-allowlist.ts:45` |
| Treasury code | A builder-fee sweep (venue balance above a float to a treasury wallet), a capital monitor (own funds against founder-set minimums), builder-fee reconciliation against the venue. All settings blank. No rebalancing, hedging or net-exposure report | `svc-trade/src/builder-fee/own-funds-sweep.ts:13-29`; `svc-ops/src/capital/desk.ts:51-55`; `svc-trade/src/builder-fee/wire.ts:160-168` |
| Builder-fee withdrawal key | Derived in-process from a seed in an environment variable | `svc-trade/src/builder-fee/wire.ts:190-205` |
| Providers | **No live counterparty anywhere**: partner bank is a TEST fixture; card issuer `none` or simulator; bank payout refuses; KYC is operator approval; the payment signer refuses mainnet; no sanctions vendor | `svc-bank/src/partner/test-partner.ts:46-63`; `svc-pay/src/rails/evm-signer.ts:4-9,22-28`; `svc-identity/README.md:94` |
| Controls | Kill switch needs MFA and a second operator but its state is a file per host; no SSO on the admin console; the travel-rule check is defined and never called | `svc-edge/src/kill-switch.ts:316-326`; `docs/OPS-KILL-SWITCH-RUNBOOK.md:31`; `svc-pay/src/travel-rule/service.ts:42,596` |
| Access for an outside system | **No machine role**: every `admin:*` scope is interactive-only; ledger service doors are limited to a closed list of services | `packages/auth/src/scopes.ts:189-199`; `services/svc-ledger/src/door-callers.ts:42-56` |

### 2.3 Readiness, by the repo's own records

- **Acceptance baseline:** 1,607 journey steps in the run, 499 failing (495 not built, 4 regressions); 380 of the failing are money steps. Read from run 1719 on 7 November, so nine days old (`docs/runbooks/journey-baseline.json:51-54`). The feature board says 157 of 163 shipped (`docs/TRACKER.md:8`); the two measure different things and the journey baseline is the stricter one. 22 journeys are parked, 7 deferred (the ops console's case queue, sanctions hits, monitoring, travel rule), 61 wait for custody.
- **Deployment:** nothing has been deployed. The staging workflow was removed on 15 November because it never ran and no host was bought (`docs/THREAT-MODEL-STAGING-DEPLOY.md:3,20`). No infrastructure code, secrets manager, alert rules or on-call. The only off-machine artefact is 28 unaudited contracts on Base Sepolia.
- **Tests:** "real app" journeys run the repo's own services against real Postgres and NATS, with the venue, bank, card and chain simulated (`docs/LOCAL-TEST-STACK.md:63-65`). CI has honest-skip guards. No external audit; the last internal audits are from August. Load test: "Recorded measurements: none".
- **Secrets:** the repo's own notes say seeds and a node credential are disclosed in git history and must be rotated or abandoned, and its CI file describes the repository as public (`docs/OWNER-ACTIONS-WALLET-RPC-SECRETS.md:34,65,80`; `.github/workflows/ci.yml:8`). **If the repository is public, treat those keys as compromised today.** This is the most urgent item in this document and it is the owner's.
- **Pace:** 2,937 commits in 30 days, 716 in 7, almost all under one shared identity; nine reverts landed in the last week.

Not checked, and why: the live GitHub state (no API access from this session); the private `project-state` repo (the owner's must-fix list and launch-hardening plan live there); `.env` files (never opened, by rule); whether any test passes (nothing was run).

## 3. Hyperliquid's rules that shape the design (official docs, fetched 2026-11-17)

Base: `https://hyperliquid.gitbook.io/hyperliquid-docs` (DOCS below).

| Rule | What it means for us | Source |
|---|---|---|
| A builder fee is set per order (builder address plus a fee in tenths of a basis point). The user must first approve a maximum rate **from their main wallet**; at most 10 approvals per user. Caps: 0.1 % on perps, 1 % on spot | The front end's revenue. One wallet signature per user at onboarding. An agent key cannot give this approval | DOCS `/trading/builder-codes`, `/for-developers/api/exchange-endpoint` |
| The builder address needs 100 USDC in perps and **standard account mode**; fees accrue per fill and are claimed through the referral-reward claim | The builder-fee address cannot be APEX's trading account (which needs unified mode for the commodity and index markets). Two addresses, by rule | DOCS `/trading/builder-codes`, `/trading/account-abstraction-modes` |
| A builder code overrides the referral code on that order | Do not plan on both incomes from one order | DOCS `/referrals` |
| Base taker 0.045 %, maker 0.015 % on perps; volume tiers from $5M in 14 days; staking discounts up to 40 % | APEX's cost per trade; tiers are per master account, so APEX's own volume, not customers' | DOCS `/trading/fees` |
| Builder-deployed markets (HIP-3): 500,000 HYPE staked for at least 183 days, slashable; deployer sets oracle, leverage, margin mode, fee share up to 50 % | Running our own market is a large, slow, slashable commitment. Not a launch item. Whether builder fees apply on HIP-3 markets is not stated | DOCS `/hyperliquid-improvement-proposals-hips/hip-3-builder-deployed-perpetuals` |
| Account modes: standard (separate balances per dex), unified (one balance backs cross positions everywhere; 50,000 actions a day), portfolio margin (needs more than $10k) | APEX pilot: unified. Builder address: standard. HYPE as margin needs portfolio margin, which a $5,000 account cannot have | DOCS `/trading/account-abstraction-modes`, `/trading/portfolio-margin` |
| API (agent) wallets sign only; 1 unnamed plus 3 named per account; expiry at most 180 days; never reuse an agent address | The self-custody model works: each user approves an agent once. Keys must be rotated at least twice a year | DOCS `/for-developers/api/nonces-and-api-wallets` |
| Rate limits per IP: 1,200 REST weight a minute; WebSocket 10 connections, 1,000 subscriptions, **10 distinct users** in user-specific subscriptions. Per address: 1 action per USDC ever traded plus a 10,000 buffer | Order limits attach to each user's own address, which is good. But a server that relays or watches fills for many users hits the per-IP limits fast. Needs design before volume (section 5, item R4) | DOCS `/for-developers/api/rate-limits-and-user-limits` |
| Within a block: orders that only post go first, then cancels, then orders that can take. Latency 0.2 s median, 0.9 s at the 99th percentile. Priority fees exist for takers, need 10 HYPE and standard mode | A taker cannot beat a maker's cancel. Speed arbitrage as a taker is the weak side by design | DOCS `/hypercore/order-book`, `/hypercore/overview`, `/for-developers/api/priority-fees` |
| Stop and take-profit orders trigger on the mark price; the market kind allows 10 % slippage; above 1,000 open orders no new trigger orders | Stops can rest on the exchange and work with our machine off (APEX built this on 2026-11-17, off until switched on) | DOCS `/trading/take-profit-and-stop-loss-orders-tp-sl` |
| USDC is native; CCTP is the preferred route; the Arbitrum bridge is deprecated | Deposits should be built on CCTP, not the old bridge | DOCS `/hypercore/usdc` |
| Terms of use | The official terms page could not be read by the tool. Secondary sources (unconfirmed) list the United States, Ontario and sanctioned territories as restricted. **Counsel must read the terms first-hand** | `https://app.hyperliquid.xyz/terms` |

## 4. The shape: three planes that never share an account

```
 Customers                     The platform's own money              APEX
 ---------                     ------------------------              ----
 own wallet / approved agent   builder address (standard mode)       trading account (unified mode)
 orders -> Hyperliquid         fee income accrues here               agent key, cannot withdraw
 builder fee on each fill ---> swept above a float ----------------> the share the owner allots,
                               to a treasury wallet                  under APEX's own caps and stops
 Intafaced ledger: only        Intafaced ledger: fees:builder,       APEX records; reports back
 the fee, never the trade      own-funds places, treasury wallet     balances and P&L, read-only
```

- **Customer plane.** Self-custody. The platform never holds the customer's collateral and is never the counterparty. Already the design in code.
- **Treasury plane.** The platform's own money: fee income, floats, reserves. It lives in the Intafaced ledger's own-funds accounts. Moves between places are the owner's, by the repo's own rule that only the owner handles real funds.
- **Trading plane.** APEX, on its own Hyperliquid account with an agent key that can trade and cannot withdraw, capped, with stops. It receives an allotment from treasury by an owner-approved transfer and returns profit the same way. It never has access to the customer plane.

What links them is information in one direction only: APEX reads **aggregates** from the platform (fee income, own-funds balances) and writes back its own balances and P&L for the capital monitor. No order-level customer data crosses.

## 5. The mechanics, ranked

Ranking is value over effort and risk, given what is true today. "Unlock" is the evidence that would move it forward.

| # | Mechanic | What it earns | What it needs | What it risks | Unlock |
|---|---|---|---|---|---|
| R1 | **Builder-fee revenue on routed flow** | The fee times the notional our customers trade. Per $1,000,000 of customer notional on perps: 1 bp = $100, 5 bp = $500, 10 bp (the cap) = $1,000 | Hyperliquid mainnet support wired into svc-trade; published fee address and rate; each user's wallet approval; reconciliation running | Legal (R-L1, R-L2); a hot key for withdrawals; a fee high enough to send users to the venue's own front end | Testnet conformance recorded; one real order end to end; counsel's answer |
| R2 | **Treasury: account for, reconcile and hold the income** | No return of its own. It is what makes every other number trustworthy | A read-only machine role in Intafaced (none exists); APEX reading Hyperliquid's public record of the builder address; a daily reconciliation of ledger against venue | Low. Read-only | The machine role; the builder address existing |
| R3 | **Treasury: put an allotted share to work in APEX's tested stack** | Whatever the stack earns after costs. Forward record so far: about one week; first verdicts are due 2027-01-28. Not yet evidence | The mainnet pilot's first weeks; the owner's allotment rule (how much, what loss ends it) | Trading losses on platform capital; capital the platform may need for floats and reserves | The pilot's forward verdict at $5,000; then a written allotment policy |
| R4 | **Shared risk: limits, kill switches, stops off one machine** | Avoided loss | APEX: exchange-side stops and a quiet-loop alert (built 2026-11-17), a server in Tokyo (owner's decision). Intafaced: a kill switch that is not a file on one host, SSO on the admin console, a relay design that survives the per-IP limits | Without it: one machine off means no stops (APEX), one host's file means a partial kill (Intafaced) | The owner's go on the server; Intafaced's own hardening list |
| R5 | **Cross-venue strategies** (funding and basis between Hyperliquid and others, same-asset gaps) | Tier 1 (hours to days): the twin-listing gaps look promising on 11 days. Tier 3 (milliseconds): not shown to pay | A second venue with its own capped key and its own capital; both legs sent together (built for the testnet 2026-11-17); the full-rate record (recorder built 2026-11-17) | Money on two venues with no netting; leg risk | Tier 1: the registered 12-week verdict. Tier 3: the full-rate study shows gaps above costs that outlast one block |
| R6 | **Data: what platform flow can legitimately tell us** | Better treasury planning: fee forecasts, float sizing, which markets to list | Only aggregates, delayed, with no account identifiers; a written data policy; the barrier that already exists in code kept in force (`packages/execution-house-tenant/src/house-intent-barrier.ts`) | The most serious conflict in this document if done wrong (C1) | A written policy the owner and counsel sign |
| R7 | **Hedging the platform's net exposure** | Avoided loss where the platform is principal | Exists only with custody on: instant convert and OTC from house inventory, merchant FX inventory, futures opened at mark. An exposure report (none exists today) | Hedging wrong, late or too large | The custody layer switched on, which is after launch; then an exposure feed first, hedging second |
| R8 | **Liquidity provision on our own venue** | Spread and fees on the own book | The own book on (custody on); the market-making fairness ADR's rules honoured; disclosure decided (it is "deferred") | The house trading against its own customers (C2). APEX's own maker test lost money to adverse selection | Custody on; counsel; a maker test that passes |
| R9 | **Our own builder-deployed market (HIP-3)** | A share of fees on a market we run | 500,000 HYPE staked 183 days or more, slashable; an oracle we operate; a new owner decision (an ADR currently bans it) | Slashing; operational failure in public | Not before launch |

**Read of the ranking.** R1 and R2 are the launch. R4 is safety and runs alongside. R3 follows the pilot's evidence. R5 follows its own gates. R6 to R9 are after launch and each starts with a flag below, not with code.

## 6. Flags: conflicts of interest (each is its own item for the owner and counsel)

Nothing below is assumed either way, and nothing is built past a flag.

- **C1. APEX trading the venue our customers' orders go to.** The platform sees customer orders before the venue does (prepare, then submit). If APEX could see or infer them it could trade ahead of them. The plan gives APEX no such access. Needed: that separation written down, enforced in access controls, and tested; and a decision on whether APEX's existence is disclosed to customers (the fairness ADR left disclosure "deferred": `docs/adr/2026-08-08-house-desk-and-market-making-fairness.md:74-76`).
- **C2. The house as counterparty.** Three code paths let the platform take the other side of a customer (section 2.1), all off. Turning any on is a decision for the owner and counsel with its own disclosure, not a configuration change.
- **C3. Is APEX the "house desk" the ADR describes?** That ADR allows a house desk on external venues only, with no queue advantage and a kill-first rule (`:36-70`). If APEX is that desk, it is bound by those rules; if it is not, what is it?
- **C4. Whose money APEX trades.** Only the platform's own funds, or also floats owed to partners, reward budgets, reserves? The plan assumes own funds only, by an explicit allotment.
- **C5. The same people on both sides.** The founders who approve treasury thresholds and unfreeze the ledger would also direct APEX. Whether that needs separation of duties is a governance question.
- **C6. The builder fee and best execution.** The platform earns more when the fee is higher and when users trade more. The code refuses best-execution claims until the owner sets the rule (`packages/venue-adapter/src/best-ex-claim-refuse.ts:1-9`). What is promised to customers about execution and fees must match what is done.
- **C7. Convert and OTC pricing** (custody on): the platform quotes its own price against customers. Who sets and audits it.

## 7. Flags: legal and licensing (each is its own item for counsel)

- **L1.** Which entity, in which jurisdiction, holds which permission for: operating an exchange front end, derivatives access, custody (if ever switched on), payments, and trading its own capital. No document in the repo says. `docs/LICENCE-POSITION.md` is about software licences.
- **L2.** Does earning a builder fee on customers' derivatives orders make the platform a broker, an introducing broker or an exchange operator where its users are?
- **L3.** Hyperliquid's terms: restricted jurisdictions, and whether the platform itself must geo-block, screen for sanctions or verify identity because it offers access. To be read first-hand; the tool could not fetch them.
- **L4.** Holding users' agent keys on our servers (the "Intafaced-held derived agent key") against keys held in the user's browser or device: does it change the custody analysis?
- **L5.** A vault or managed strategy offered to users, if ever proposed: is it a collective investment scheme or a managed account?
- **L6.** The platform's own trading on the venue it routes users to: what must be separated and what must be disclosed.
- **L7.** What may be said about Hyperliquid in the product, under its foundation's trademark guidelines.
- **L8.** Using platform data for trading decisions, even aggregated: data-protection and market-conduct rules.
- **L9.** Sanctions and AML duties at launch: the ops console's sanctions, monitoring and travel-rule journeys are deferred, and KYC is operator approval only.

## 8. Rust, measured

**APEX.** Unchanged from `docs/ARCHITECTURE_REVIEW.md`: one order takes about 2.1 s, of which the Python is a few milliseconds; the exchange itself takes 0.2 to 0.9 s. A rewrite saves under 1 % and replaces 29,000 tested lines. The seam for a compiled executor exists (a venue has three calls) and stays open for a tier-3 hot path if the full-rate study ever shows one.

**Intafaced.** Facts a decision rests on:

| Component | Size | Benchmark in the repo | On the launch path? |
|---|---|---|---|
| `svc-matching` (order book, journal, replay) | about 18,900 lines | A bench script that is explicitly not a gate and has no recorded figures; the stated target is under 5 ms at the 99th percentile; the stated trigger for a Rust port is more than 10,000 orders a second sustained, "not measured" | **No.** Off unless custody is on |
| `svc-ws` (depth, tape, candles) | about 15,000 lines | None | **No.** Built from the own book |
| `svc-fix`, `sbe-codec` | about 600 lines each | None | **No.** They front the own book |
| The launch path: svc-trade's venue door | prepare, customer signs, submit over HTTP | None | **Yes.** Its time is one HTTP call to Hyperliquid, 0.2 to 0.9 s on their side |

A Rust matching prototype existed and was deleted as unwired (`docs/ARCHITECTURE.md:26`). There are zero Rust files today.

**View.** Moving Intafaced's server side to Rust now would rewrite code that is not on the launch path, to beat a performance target nobody has measured, while 499 acceptance steps are still failing and nothing is deployed. The order of work that the evidence supports: (1) launch on Hyperliquid's liquidity in TypeScript; (2) run the load test the runbook already describes and record the result; (3) only if the own book is switched on **and** measured throughput approaches the 10,000 a second trigger, port the matching core alone, behind its existing interface, with the replay journal as the conformance test. That is a contained rewrite with a clear pass mark. A whole-server rewrite has neither.

## 9. Staged plan, with gates

Each stage starts only when the gate before it is met. Nothing in the Intafaced repo is built without the owner's go.

| Stage | What | Gate to start | Done when |
|---|---|---|---|
| 0. Now | Owner: rotate or abandon the disclosed keys; confirm whether the repo is public. Counsel: L1 to L3 | none | Keys rotated; first answers in writing |
| 1. APEX pilot (independent of Intafaced) | Arm the $5,000 mainnet pilot with exchange-side stops and the quiet alert; Tokyo server | The owner's steps in `docs/AGENT_HANDOFF.md` | Four clean weeks; failed orders zero; stops rehearsed |
| 2. Intafaced reaches Hyperliquid on testnet | Wire `venue-hyperliquid` into svc-trade behind its existing door; add a WebSocket fill and price feed; record the conformance run in CI | Owner's go to build in the Intafaced repo | A real-app journey places, fills and cancels on Hyperliquid testnet with a builder fee attached and reconciled |
| 3. Treasury link, read-only | A machine role in Intafaced with read-only scope for fee revenue, own-funds balances and reconciliation results; APEX reads it and the builder address's public record; daily reconciliation and a treasury page in the Control Center | Stage 2; C1 and C4 written down | Ledger and venue agree to the cent for 14 days |
| 4. Mainnet launch of routed flow | Mainnet in the adapter; owner values set; launch-readiness list (section 11) green | Stage 3; L1 to L4 answered; external audit | Real users, real builder fees, reconciled daily |
| 5. Treasury allotment to APEX | An owner-approved transfer of a fixed share of swept fees to the APEX account, with a written loss limit | The pilot's forward verdict (earliest 2027-01-28); stage 4 running | Allotment policy signed; first transfer |
| 6. Cross-venue, tier 1 | The twin executor with real money, small; a second venue read-only then capped | The registered 12-week verdict; isolated-margin measurement | Leg failures within the registered bound |
| 7. Later, each behind its flag | Exposure feed and hedging (custody on); own-book liquidity; HIP-3; tier 3 if the study pays | Custody decision; C2, C7, L5, L6 | n/a |

**What APEX needs built on its own side for stages 3 and 5** (planned, not started): a treasury reader (HTTP client for the machine role, read-only); a builder-fee monitor reading Hyperliquid's public info for the builder address; a reconciliation job with an alert on any difference; an allotment ledger (transfers in and out, the loss limit, a hard stop that returns to cash); a Treasury page in the Control Center. None of it touches the strategies.

**What Intafaced needs** (proposals for its own tracker, not built): mainnet support and wiring of the Hyperliquid adapter; a Hyperliquid WebSocket feed; a relay design within the per-IP limits (submit from the client where the customer signs in the browser, or several egress addresses, measured against the documented limits); a per-user nonce source that survives a restart (it is per-process memory today: `packages/venue-hyperliquid/src/core.ts:50-55`); agent keys not all derived from one seed; a read-only machine role; a shared kill-switch store; the builder-fee withdrawal key in a signer, not an environment seed.

## 10. Decisions that are the owner's

1. Is the Intafaced repository public? If yes, rotate the disclosed keys today.
2. Engage counsel on L1 to L4 now; they gate stage 4.
3. Go or no-go to build stage 2 in the Intafaced repo (testnet wiring only).
4. The builder fee rate, and the address that receives it (a new address, standard mode, never APEX's).
5. Whether APEX is the house desk of the fairness ADR, and whether its existence is disclosed (C1, C3).
6. The treasury allotment rule for stage 5: what share of swept fees, what loss ends it.
7. The Tokyo server (also in `docs/ARCHITECTURE_REVIEW.md`).
8. Rust: accept the view in section 8, or name the measurement that would change it.

## 11. Launch-readiness list for Intafaced

What must be true before real users and real volume. Evidence is what the repo shows today.

| # | Must be true | Evidence today |
|---|---|---|
| 1 | Disclosed secrets rotated or abandoned | **None.** Open owner action (`docs/OWNER-ACTIONS-WALLET-RPC-SECRETS.md`) |
| 2 | Hyperliquid mainnet adapter wired into svc-trade | **None.** Testnet only, unwired |
| 3 | Hyperliquid testnet conformance recorded in CI | Partial: a script, run by hand, no recorded result |
| 4 | One real order end to end on mainnet with the builder fee reconciled | **None** |
| 5 | Builder fee address and rate published; user approval flow proven | **None.** Values blank |
| 6 | Owner values set: slippage, spread, listings, limits, sanctions list | **None.** 987 distinct "unset" refusal codes in source |
| 7 | Launch journeys green on `main` | Partial: 499 of 1,607 steps failing in the 7 November baseline |
| 8 | The "before real money" slices built | **None.** 28 listed |
| 9 | A production host, infrastructure as code, one deployment exercised | **None.** Nothing ever deployed |
| 10 | Secrets in a manager; service keys only; ledger idempotency set to refuse | Partial: a production boot guard exists (`packages/config/src/production-posture.ts`) |
| 11 | Admin console behind SSO or a network rule | **None.** Named a ship gate in the runbook |
| 12 | Kill switch shared across hosts | Partial: works per host |
| 13 | Database backup and a restore drill on the production shape | Partial: a local drill, archived; production restore "unproven" |
| 14 | Monitoring, alert rules, on-call | **None.** One dashboard, no alerts |
| 15 | Load test recorded | **None** |
| 16 | External security audit; smart-account contracts audited | **None.** Internal audits from August only |
| 17 | Sanctions screening proven; AML monitoring; travel rule | Partial to none: screening code exists; the journeys are deferred; the travel-rule check is never called |
| 18 | KYC provider, if the legal answer requires one | **None.** Operator approval only |
| 19 | Notification gateways live (margin calls reach a phone) | Partial: adapters built, no credentials |
| 20 | Relay design within Hyperliquid's per-IP limits, measured | **None** |
| 21 | Per-user nonces survive a restart; agent keys not from one seed | **None** |
| 22 | Builder-fee withdrawal key in a signer | **None.** Environment seed |
| 23 | Launch money model ADR accepted | Partial: "Proposed" |
| 24 | Legal position per activity and jurisdiction; Hyperliquid's terms read | **None** in the repo |
| 25 | Incident runbook; CI gates; ledger invariants and reconciliation | **Exists** (`docs/runbooks/INCIDENT-MONEY-PATH-RUNBOOK.md`; `.github/workflows/`; `services/svc-ledger/src/ledger/reconcile.ts`) |

One exists in full, eight are partial, sixteen have no evidence. The strongest part of the platform is the ledger and its test discipline. The gap is everything between the code and the outside world: a venue, providers, a host, keys, and the legal position.

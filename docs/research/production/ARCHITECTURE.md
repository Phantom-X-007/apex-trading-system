# APEX production architecture (servers abroad), 2026-11-26

**Status:** a proposal for the owner, not deployed. No server, account or key exists yet.

**Scope.** The owner has made the legal call to run production on servers outside Indonesia. **The PC itself still never tunnels around the national filter**: no VPN, proxy, mirror or alternate domain, and no relaying venue traffic through the server (§9).

**Source tags:**
- **OFF**: venue, AWS or vendor documentation.
- **COM**: press, third-party measurement or mirror.
- **INF**: our own inference.

The pages were read on 2026-11-26. okx.com, bybit.com help pages and fapi.binance.com are blocked from the PC, so those facts come from official GitHub docs, search snippets of the official page, or third parties, and are tagged accordingly.

## 1. Where the venues are: all four are now in AWS Tokyo

| Venue | Matching engine / API location | Evidence | Tag |
|---|---|---|---|
| **Hyperliquid** | Validators in Tokyo (AZ1, AZ2, AZ4); API behind AWS CloudFront | [Glassnode latency notes](https://latency.glassnode.com/cex/about); press, 24 validators in ap-northeast-1 | COM |
| | The Foundation non-validating node runs in **apne1-az1** | [HL docs: foundation non-validating node](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/nodes/foundation-non-validating-node) | OFF |
| | "For lowest latency, run the node in Tokyo, Japan" | [hyperliquid-dex/node README](https://github.com/hyperliquid-dex/node) | OFF |
| **Binance** spot + USDⓈ-M | AWS Tokyo. WS API and FIX "go straight to AWS Tokyo". No Binance statement found. | [Glassnode](https://latency.glassnode.com/cex/about) | COM |
| **Bybit** (all engines) | "migrated its trading and matching engine service to **AWS Tokyo (apne1-az4)** on 12 Nov. 2026"; hostnames unchanged | [Bybit v5 docs banner](https://bybit-exchange.github.io/docs/v5/rate-limit) | OFF |
| **OKX** | Latency-sensitive trading moved **Hong Kong → Tokyo**, complete ~5–6 Aug 2026; endpoints unchanged. **Cloud provider not stated** (previously Alibaba Cloud HK). | [ValueTheMarkets, 2026-08-05](https://www.valuethemarkets.com/cryptocurrency/news/okxs-strategic-move-to-tokyo-improving-trade-execution-in-crypto); [edgeX news, 2026-08-06](https://pro.edgex.exchange/en-US/news/article/okx-relocates-trading-infrastructure-hong-kong-to-tokyo) | COM |

Track D/E's assumption of Bybit in Singapore and OKX in Hong Kong is out of date. **One region, ap-northeast-1, now covers all four venues.** The remaining choice is the availability zone.

### 1.1 Round trips from AWS Tokyo, Singapore and Hong Kong

| From → to | p50 RTT | Source | Tag |
|---|---|---|---|
| Tokyo, same AZ (c7i.large, sockperf) | ~50 µs (25 µs one-way) | [Classmethod, 2026-07-13](https://dev.classmethod.jp/articles/tokyo-osaka-az-latency/) | COM |
| Tokyo, cross-AZ (az1↔az2 / az1↔az4 / az2↔az4) | ~1.2 / 1.7 / 1.6 ms (one-way ×2) | same | COM/INF |
| Tokyo, within region (any AZ pair) | 1.48 ms | [cloudping.co](https://www.cloudping.co/) | COM |
| Singapore ↔ Tokyo | 70.2–70.4 ms | cloudping | COM |
| Hong Kong ↔ Tokyo | 52.1–52.4 ms (economize.cloud: 51.97) | cloudping | COM |
| Singapore ↔ Hong Kong | 33.9–34.0 ms | cloudping | COM |
| AWS guidance | same AZ "generally sub-millisecond", cross-AZ "single-digit millisecond" | AWS Architecture Blog, "AZ affinity" (snippet) | OFF |
| PC (Indonesia) → Binance REST | 128 ms p50 (p5 117) | measured, E §6 | measured |

**Expected network round trip to each venue gateway:**

| Venue | From Tokyo | From Singapore | From Hong Kong |
|---|---|---|---|
| Binance, Bybit, OKX | ~0.05–1.7 ms, depending on whether we share the venue's AZ | +70 ms | +52 ms |
| Hyperliquid | network is single-digit ms; total is dominated by HL's pipeline (below) | +70 ms | +52 ms |

**Hyperliquid's pipeline:**
- Official: a co-located client sees **0.2 s median / 0.9 s p99** from sending a request to receiving the committed response ([HL docs: HyperCore overview](https://hyperliquid.gitbook.io/hyperliquid-docs/hypercore/overview), OFF).
- Measured by Glassnode in March 2026 from AWS Tokyo: **884 ms median** for market orders, ~5 ms of it network and ~879 ms server side (COM).
- Measured on the PC: data arrives ≥ 222 ms after block time, ~60 ms of which is network.

**Uncertainty:**
- Binance's and OKX's AZ, and OKX's cloud provider, are unknown. Expect ±1.5 ms between AZ choices.
- Venue gateway processing (not measured) dominates the network term.
- HL's order path is 0.2–0.9 s whatever the placement.

**First server task:** measure RTT to each venue's REST time endpoint and WS event lag from small instances in az1, az2 and az4 for a day, then place the primary in the best AZ. The collector's clock probes do exactly this (§8).

## 2. Placement

| Role | Where | Why |
|---|---|---|
| **Primary trading host** (OMS, strategies, risk, carry book, HL/CEX order entry) | AWS ap-northeast-1. AZ chosen by the §1.1 measurement; az4 is Bybit's, az1 the HL Foundation node's. | All four engines are in Tokyo |
| **HL non-validator node** (HyperCore + HyperEVM state, own RPC) | Tokyo, separate instance, ideally the primary's AZ | Gossip peers and validators are in Tokyo |
| **MEV keeper** (kit v2.1, sealed) | Tokyo, on the primary or its own small host, reading the local node | N+1 admission (RESCORE §5) |
| **Tape collectors** | Tokyo, on the primary at first | Same clocks as trading |
| **Warm standby** | ap-southeast-1 (Singapore, +70 ms) | Standby only cancels and flattens, so latency does not matter; it should survive a Tokyo-region event |

Hong Kong (+52 ms) is no better than Singapore for a standby. OKX's move removed the reason to have a host there.

## 3. Hyperliquid private node, HyperEVM RPC, WS vs REST

**Non-validator node** ([README](https://github.com/hyperliquid-dex/node), OFF):

| Item | Detail |
|---|---|
| Hardware | 16 vCPU, 128 GB RAM, 500 GB SSD; Ubuntu 24.04 only. Logs are ~100 GB/day at default settings, so prune. |
| Network | Ports 4001/4002 open for gossip. At least one peer IP in `~/override_gossip_config.json`; `gossipRootIps` lists peers. |
| Flags | `--serve-eth-rpc` (HyperEVM JSON-RPC on `localhost:3001/evm`); `--serve-info` (`localhost:3001/info`, local-state requests only, no WS); `--write-trades`, `--write-order-statuses`, `--batch-by-block`, `--disable-output-file-buffering` |
| **Not an order path** | `/exchange` is "completely unavailable on non-validator nodes" ([Chainstack HL FAQ](https://docs.chainstack.com/docs/hyperliquid-infrastructure-faq.md), COM). HyperCore orders still go to `api.hyperliquid.xyz`. |
| What it buys | Block-by-block HyperCore and HyperEVM state with no public rate limit (public EVM RPC: **100 req/min**, [HL rate-limit page](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/rate-limits-and-user-limits), OFF; the JSON-RPC page contradicts it). Precompile reads with Core state (A §5). The keeper's N+1 reaction. |
| Instance | r7i.4xlarge (16 vCPU / 128 GiB): **$1.2768/h ≈ $932/mo** in Tokyo, plus 1 TB gp3 ≈ $96/mo (AWS price files, 2026-11-24) |

**HyperEVM transaction sending.** `eth_sendRawTransaction` on a non-validator node is undocumented, so broadcast every signed keeper transaction **in parallel** to:
1. the official RPC;
2. one paid provider;
3. the own node, if it relays.

Paid options (vendor-authored comparison, COM):

| Provider | Shared plans | Dedicated |
|---|---|---|
| Chainstack | $49–499/mo | $1,489–2,037/mo |
| Dwellir | $49–999/mo | cluster from $4,000/mo |
| QuickNode | $49–999/mo, EVM only | — |
| dRPC | ~$6 per 1M requests | — |

Recommendation: the own node plus one **shared** plan (≤ $199) as read/send fallback. A dedicated provider node only if the own node proves unstable.

**HyperEVM limits:** `eth_call` serves the latest block only, and `eth_getLogs` accepts ≤ 4 topics over ≤ 50 blocks on the official RPC (OFF). The keeper indexes from its own node.

**WS for all market data; REST only for snapshots, clock probes, reconciliation and fallbacks.**

| Venue | Market data | Exchange timestamp |
|---|---|---|
| Hyperliquid | `l2Book` (pushed on blocks ≥ 0.5 s apart), `bbo` (per changed block), `trades` | `time` (OFF) |
| Binance spot | `@bookTicker`; `@depth@100ms`; `@aggTrade` | **None** on bookTicker; diff-depth has `E`; aggTrade has `E` and `T`; `timeUnit=MICROSECOND` available (OFF, GitHub spot docs) |
| Binance USDⓈ-M | `@bookTicker`; `@depth@100ms` (no `@0ms` found); `@aggTrade` | `E` and `T`. URLs are moving to `/public` and `/market` paths per the "WebSocket change notice" (OFF, snippet): **re-check before the first run** |
| Bybit | `orderbook.1` (10 ms), `orderbook.50` (20 ms), `publicTrade` | `ts` = system time, `cts` = matching engine (OFF) |
| OKX | `bbo-tbt` (10 ms), `books5` (100 ms), `trades` on `wss://ws.okx.com:8443/ws/v5/public` | `ts` (OFF snippet) |

## 4. Order entry and rate limits per venue

| Venue | Order path | Limits (OFF unless tagged) |
|---|---|---|
| **Hyperliquid** | Signed actions to `api.hyperliquid.xyz/exchange`, REST or WS `post` (≤ 100 in-flight posts per IP); median 0.2 s to commit | **REST:** 1,200 weight/min/IP; exchange action weight 1 + ⌊batch/40⌋. **WS:** 10 connections, 1,000 subscriptions, 2,000 msgs/min per IP. **Address:** 1 request per 1 USDC traded + 10,000 initial buffer; when exhausted, 1 per 10 s (cancels get more). **Open orders:** 1,000 by default, +1 per $5M volume, max 5,000. |
| **Binance spot** | REST `api.binance.com` or the WS API | 6,000 weight/min/IP; 100 orders per 10 s; 200,000 orders/day (live `exchangeInfo` 2026-11-26). 429 → back off; ignoring it brings a 418 ban of 2 min–3 days. WS: 5 msgs/s in, 1,024 streams/connection, 24 h lifetime. |
| **Binance USDⓈ-M** | REST `fapi.binance.com` or the futures WS API | 2,400 weight/min/IP; 1,200 orders/min/account; 300 orders per 10 s ([FAQ, 2026-06-30](https://www.binance.com/en/support/faq/281596e222414cdd9051664ea621cdc3)); fstream 10 msgs/s in, 200 streams/connection (snippet) |
| **Bybit v5** | REST or WS trade | 600 HTTP requests per 5 s per IP (a 403 means wait ≥ 10 min). Per UID, `order/create` ~10/s on derivatives and 20/s spot; the category mapping is inferred, so confirm it. WS ≤ 500 new connections per 5 min. |
| **OKX v5** | REST or private WS | Place order: 60 per 2 s per user+instrument; batch 300 per 2 s; 1,000 order/amend per 2 s per sub-account (COM mirrors). WS: 3 connections/s/IP, 480 subscribe-or-login per hour per connection (OFF snippet). |

**Implications for APEX:**
- **The HL address budget binds a busy quoting loop.** One request per 1 USDC traded, so a book that cancels and replaces often must trade enough volume or batch.
- **Every venue's IP budget is per IP.** Collectors and trading on one host share it. Give the collectors their own Elastic IP once volumes grow.
- **Venue specifics to wire in:**
  - Binance `X-MBX-USED-WEIGHT` headers;
  - Bybit `X-Bapi-Limit-Status`;
  - HL `userRateLimit`.

## 5. Key custody

| Tier | What | Where it lives | Rights |
|---|---|---|---|
| **Cold owner** | Exchange master logins with 2FA; HL master wallet; MEV executor owner/treasury | Owner's hardware wallet / phone, **never on a server** | Withdrawals, approving agents, address whitelists, key revocation |
| **HL hot operator** | One HL **API (agent) wallet per process**, approved by the master | Server secret store (§7) | Trade and cancel; **cannot withdraw** (withdraw and usdSend need the master) |
| **Binance hot operator** | Self-generated **Ed25519** key on a strategy sub-account | Server secret store | Reading + spot/futures trading only. **Withdrawals off.** |
| **Bybit hot operator** | Sub-account key, `readOnly=0` | same | ContractTrade + Spot only, **no Wallet/Withdraw** (withdraw is master-only anyway) |
| **OKX hot operator** | Sub-account key | same | **Trade only**, never Withdraw |
| **HyperEVM keeper** | Hot operator EOA with a small gas float | same | Can call the sealed executor; the executor's owner/treasury are cold |

**HL agent details** ([nonces and API wallets](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/nonces-and-api-wallets), OFF):
- The 100 highest nonces are kept per signer. A new nonce must be above the smallest stored nonce and unused, and within (T − 2 days, T + 1 day) of block time.
- Sub-accounts that share an agent share its nonce set, so each process gets its own agent.
- A pruned agent address is never reused.
- Master accounts start with 3 agent wallets, +2 per sub-account ([sub-accounts](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/sub-accounts)).
- The 90/180-day expiry is from third parties only (COM).

**Binance details** ([API key FAQ, 2026-11-06](https://www.binance.com/en/support/faq/360002502072), OFF):
- An IP restriction is mandatory before withdrawal permission can be enabled.
- System HMAC keys with no IP restriction can only read.
- Keys created before the futures account was opened cannot enable futures.
- **Always IP-bind** to the server's Elastic IPs.

**Bybit details:**
- `expiredAt` applies only to keys without a bound IP (OFF), so bind the IP.
- The often-quoted 90-day lifetime comes from third parties only.

**OKX details:**
- Trade/withdraw keys with no bound IP are **deleted after 14 days of inactivity** (OFF snippet), so bind the IP.
- Up to 20 IPs per key.

**Rules:**
1. **Venue-side address whitelists on every master account,** with withdrawals restricted to owner-controlled addresses. Moving funds between venues is an owner action, done from the owner's device. APEX code never holds a withdrawal-capable credential.
2. **One sub-account per strategy family** (carry, funding premium, MEV treasury), so a bug in one cannot touch another's margin.
3. **Keys reach the server out of band,** never through git or the PC→server deploy bundle. `deploy/README.md` already keeps the mainnet agent key in a server-local env file.

## 6. Fees used in the re-score (and what the tiers cost)

| Venue | Base | Reachable tier and requirement | Source |
|---|---|---|---|
| HL perp | 4.5 / 1.5 bp | T1 > $5M 14 d: 4.0 / 1.2. T3 > $100M: 3.0 / 0.4. × (1 − staking discount): Silver = 1,000 HYPE ≈ $62k staked → −15 %. | [HL fees](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees), live `userFees` (D §1.1) |
| HL spot | 7.0 / 4.0 bp | T1 6.0 / 3.0; stable pairs −80 % taker | same |
| Binance spot | 10 / 10 bp; BNB −25 % → 7.5 / 7.5 | VIP1 (≥ $1M 30 d or holder rule) + BNB: 7.5 / 6.75 | [binance.com/en/fee/schedule](https://www.binance.com/en/fee/schedule) (D §1.2) |
| Binance USDⓈ-M | 5.0 / 2.0 bp; BNB −10 % → 4.5 / 1.8 | **The VIP table is not fetchable** (JS page). Third party: VIP1 = 5 BNB + $5M 30 d | [FAQ 360033544231, 2026-05-01](https://www.binance.com/en/support/faq/360033544231) |
| Bybit derivatives | 5.5 / 2.0 bp; the MNT discount excludes API bots | VIP1 ≥ $100k assets: 4.0 / 1.8 (D §1.2; the bybit.com page is blocked here) | snippet / D |
| OKX swaps | 5.0 / 2.0 bp | VIP1 ≥ $100k assets: 4.5 / 1.6 (D §1.2; blocked here) | D |

## 7. Failover, monitoring and kill switches

**Single writer.** Exactly one host is armed to *open* risk. `deploy/` already requires `APEX_HOST_ID`, and an arming is recorded under that host's name. The standby holds keys that can only **cancel and reduce**: risk reductions (HALT/FLATTEN) are never blocked (AGENTS.md).

**Failover sequence:**
1. The primary loses its heartbeat.
2. The `quiet-alert` dead-man (deploy/compose.yml) pages the owner after 12 minutes.
3. The standby cancels open orders and, if the owner says so, flattens.
4. The standby is never promoted to an opener automatically.

**Venue-native dead-man switches** are the last line if both hosts die. Enable each where the venue offers it, and verify its parameters in the venue docs before enabling (INF, not re-verified this session):
- Hyperliquid `scheduleCancel`;
- Binance futures auto-cancel countdown;
- Bybit disconnect-cancel-all;
- OKX cancel-all-after.

Exchange-side stops (`apex/live/exch_stops.py`) keep positions protected with no host alive.

**Kill switches, in escalating order:**
1. **Strategy disarm:** `state/mainnet/ARMED` removed. The OMS switches keep the owner's launch posture (19 of 21 ON since 2026-12-01); a switch arms nothing, so removing `ARMED` is the disarm.
2. **HALT:** cancel all, open nothing.
3. **FLATTEN:** reduce-only to zero.
4. **Key revocation from the owner's phone:**
   - deregister the HL agent by approving a replacement;
   - delete the CEX keys;
   - for the keeper, drain its gas float and pause the executor from the cold owner.

**Monitoring.** Every item alerts; each venue clock and the host clock are kept apart, per GROUND_TRUTH.

| Signal | What is watched |
|---|---|
| Clocks | chrony on the Amazon Time Sync Service; venue REST time probes every 15 s (collector); offset drift > 5 ms |
| Market data | Per venue/channel WS lag (receipt − venue time, after offset), sequence gaps (`SeqTracker`), reconnects, the HL node's block height vs `api.hyperliquid.xyz` |
| Orders | Ack latency p50/p99 per venue; reject codes; rate-limit headroom (§4 headers); in-flight cloids older than N s (`apex/live/inflight.py`: lookup first, never resend blindly) |
| Positions | Venue positions and margin reconciled every minute (`apex/live/reconcile.py`); cross-venue leg imbalance for carry/premium books; liquidation distance |
| Keeper | Attempts, reverts, gas and priority-fee spend vs the owner's daily cap (kit v2.1: ≤ 30 % of net, ≤ $250/tx) |
| Ledger | Hash-chain verify (`apex/fund/ledger_verify.py`) daily |

## 8. Monthly cost (AWS on-demand, Linux, price files of 2026-11-24)

| Item | Spec | $/month |
|---|---|---|
| HL non-validator node | r7i.4xlarge Tokyo + 1 TB gp3 | 932 + 96 = **1,028** |
| Primary trading + collectors | c7i.2xlarge Tokyo (8 vCPU / 16 GiB) + 400 GB gp3 | 328 + 38 = **366** |
| Warm standby | c7i.xlarge Singapore (half of c7i.2xlarge at $0.4116/h) + 100 GB | ≈ 150 + 10 = **160** |
| AZ placement probes, first week only | 3 × c7i.large for 7 days | ≈ **20** one-off |
| Paid HyperEVM RPC fallback | shared plan | **49–199** |
| Egress | ~200 GB/mo at $0.114/GB (Tokyo first 10 TB); market data in is free | **≈ 25** |
| Tape archive, S3 + snapshots, logs, secrets, KMS (INF; not priced from source files this session) | | **≈ 50–100** |
| **Total** | | **≈ $1.68k–1.88k/mo** |
| Variant: dedicated provider node instead of own node | Chainstack dedicated | +$460 to +$1,010 vs the own node |

**What it buys.** The production-only increments in RESCORE §0 are worth roughly **$2–4k/month** if they land in their ranges:
- liquidations: $46–92/day;
- atomic arbitrage: $15–34/day;
- the static perp premium: $10–15/day per $100k.

That is about the server bill. **The server is justified by uptime and safety for the carry book and the mainnet pilot first.** The PC was asleep 142 of 336 hours (deploy/README.md), and exchange-side risk cannot wait for it to wake up. Extraction income comes second.

## 9. The Indonesia boundary

- The PC never uses a VPN, proxy, mirror or alternate domain. The tape collector enforces this: it refuses any `*_PROXY` variable and opens sockets with `proxy=None`.
- The PC never relays venue traffic through the server: no SOCKS, no port forwards to venue hosts, no "remote browser".
- The PC manages the server over SSH and the Control Center. Raw tapes of venues that are blocked in Indonesia stay on the server and are analysed there; **only derived reports** come back.
- Whether derived reports may come back, and which entity runs the servers, are owner and legal decisions. This document assumes the owner's stated call and nothing beyond it.

## 10. Mapping to existing APEX pieces

| Piece | Today (PC) | On the servers |
|---|---|---|
| **Mainnet pilot guards** | `state/mainnet/ARMED` ships absent; `cap_usd` and HALT/FLATTEN via `apex/app/controls.py`; `apex/live/order_gate.py`, `inflight.py` (deterministic cloid, lookup first), `reconcile.py`, `exch_stops.py`, `restart_on_boot.py`; 21 OMS switches OFF | Same code, `mainnet` compose profile on the primary only; the arming recorded under `APEX_HOST_ID=tokyo-1`; the standby never armed. **Lane B, owner approval to arm.** |
| **Deploy kit** | `deploy/compose.yml`: recorder, tick, watch, outcome, quiet-alert; profiles mainnet/app/twin/fullrate; prepared, never run | Rent the Tokyo primary per §8. Proposal (not done here): a `tape` profile that runs `scripts/collect_venue_tape.py` per venue with `APEX_TAPE_SITE=server` |
| **MEV kit v2.1** | Sealed (`mev_bot/`, `contracts/`); `mev_bot/setup_tokyo_vps.sh` already targets ap-northeast-1; owner's priority-bid rule; dry runs 3 and 5 at $0 would-capture | Run on the primary against the own node (`localhost:3001/evm`) with multi-broadcast sends; DRY_RUN until the owner sets `APEX_MEV_LIVE_ARMED=1`. **Sealed: no edit without the owner's yes.** |
| **Carry book** | `apex/fund/carry_forward_book.py` (paper), ticked hourly by keepalive on the PC | Move the tick to the server's `tick` service. Add the static short-HL / long-Binance perp premium as a paper-shadow sleeve (RESCORE §2). Latency-insensitive. |
| **Research collectors** | E/A/C samplers on the PC (2 Hz REST, public RPC) | `scripts/collect_venue_tape.py` on the server (COLLECTORS.md) |

# RedStone Atom / Pyth OEV competitor executor: design spec

*Status: design only, Lane A, 2026-11-26. Nothing in this document authorizes a deployment, a deposit, an API-key request, contact with RedStone, or any change to the sealed `mev_bot/` v2.1 kit or `contracts/`. Every one of those is an owner decision and a Lane B change (section 9). The reference math is `apex/oev_oracle_engine.py` (paper-shadow, `LIVE_ORDER_CAPABLE = False`), tested by `tests/test_oev_oracle_engine.py`.*

---

## 0. Summary

- **Who wins today.** On HyperEVM, liquidations go to whoever controls the oracle update. RedStone Atom OEV executors took **80% of Morpho's 30-day bonus** ($252k of $314k) and **90% of HyperLend's 7-day bonus** ($57.4k of $64.1k). The RedStone adapters hard-code their updater whitelists in bytecode, so a public searcher cannot push the signed price itself ([G §1.1–1.2](../research/mev/G_flashloan_round2.md), [F §5](../research/mev/F_morpho_liquidation_map.md)).
- **What it costs to compete.** Atom solvers already bid **75–88% of gross bonus**. The 8 active solvers leave about **12–20%** of the Atom bonus to all solvers combined. Winning 20–30% of auctions is worth an estimated **$25–60/day on average**, arriving mostly on crash days ([G §1.3](../research/mev/G_flashloan_round2.md)).
- **What this spec adds.**
  1. A multi-oracle radar that measures the *OEV window*: how long and how far the push oracle trails the fast feeds.
  2. A liquidation-cliff ladder.
  3. The auction economics, written as exact formulas.
  4. A latency budget under 50 ms.
  5. A callback-adapter interface that works with the sealed v2.1 executor without changing its bytecode.
  6. The game theory behind the bid cap.
  7. The Lane B gate that a live solver must pass.
- **The binding decision is the bid share.** The APEX v2.1 rule bids at most **30%** of net (hard maximum 50%), capped at **$250 per transaction and $250 per day**. Measured competitors bid 75–88%. Under the current rule APEX wins an Atom auction **only when nobody else bids**. The radar flags this per opportunity (`outbid_by_competitors`). Raising the cap is the owner's call, and it should come only after forward evidence (section 5).

---

## 1. Measured baseline (from the repo's research, not re-measured here)

| Fact | Value | Source |
|---|---|---|
| Morpho liquidations, 30 d | 189 liqs, $3.42M repaid, $314k bonus; 80% via Atom bundler `0xf2314753…` | F §5 |
| HyperLend liquidations, 7 d | $576.7k repaid, $64.1k bonus; 90% via `0x7a0ea1f7…` | C §4, G §1.1 |
| Public (non-Atom) liquidators | waited 0–3 blocks for the relayer push and paid ~12% of bonus in priority fees (up to 36,500 gwei) | F §5 |
| Atom bid share of gross bonus | Morpho 75.1% value-weighted (median 82.5%); HyperLend 84.1% (intraday ~77%, median ~87%) | G §1.3 |
| Active Atom solvers | 8 (Morpho), 6 (HyperLend), 5 of them overlapping | G §1.3 |
| Solver bond | `deposit()` ≥ 0.1 HYPE; `requestWithdraw` + 24 h cooldown | G §1.3 |
| Bid payment gas | `BID_PAY_GAS_LIMIT = 100,000`, `GAS_OVERHEAD = 35,000` | G §1.1 |
| Auction stream | ~300–400 ms WebSocket rounds, API key gated (terms UNVERIFIED) | G §1.3 |
| Cliff (HYPE shock, Morpho) | −17.5% → $1.23M debt; −20% → $2.06M ($185k bonus); −25% → $8.1M ($885k) | F §3 |
| Bonus vs exit cost | bonuses 438–1,268 bp vs exits of 8–75 bp at $100k | F §2 |
| Daily value regime | 292 of 366 days had a HYPE intraday drop < 5%; the median day's bonus was $1–2 | F §5 |
| Block ordering | by burned priority fee; no visible public mempool; bots land at N+1 | C bottom line |
| Small block | ~1 s, 3,000,000 gas (measured 2026-11-25); a median liquidation uses 806k gas, so it fits | `mev_bot/hl_big_blocks.mjs`, C §4 |
| Today's APEX scan latency | 9–47 s dry-run over public RPCs | research README |

---

## 2. How OEV auctions work

### 2.1 Why oracle-extractable value exists

A lending position becomes liquidatable when an **oracle update** moves its health factor below 1, not when the market moves. The searcher who places a liquidation immediately after the update, in the same block, takes the bonus. Who gets that slot depends on the oracle type:

- **Push oracles** (RedStone push adapters, Chainlink): a relayer or DON transaction writes the new price on chain. Whoever orders transactions around that write gets the backrun. Without an auction, the value leaks to block builders or priority-fee races.
- **Pull oracles** (Pyth, RedStone pull): anyone can submit a signed price with their own transaction, so the update and the liquidation are atomic in one transaction. A protocol that accepts any fresh signed price makes this a pure latency race. A protocol whose adapter whitelists updaters (both HyperEVM RedStone adapters, G §1.2) turns update rights into an exclusive asset, which can then be auctioned.

**OEV recapture** auctions that exclusive right off-chain and pays most of the proceeds back to the protocol.

### 2.2 RedStone Atom (live on HyperEVM; verified on chain in G §1.1–1.3)

1. RedStone's off-chain auctioneer streams liquidation opportunities to authenticated solvers over a WebSocket. A round takes ~300–400 ms.
2. Each solver returns a sealed bid: `bidAmount` (native HYPE wei), a signature (`liquidationSig`) committing to bid, nonce and callback, a `maxTxGasPrice`, and its `operationCallback` contract and `operationData`.
3. The winner's bundle is executed through the protocol's Atom Executor proxy (`execute`, selector `0x9038624a`). In one transaction it:
   1. pushes the signed `priceUpdate` to the protocol's RedStone Multi-Feed Adapter, where the executor is a whitelisted updater;
   2. calls `operationCallback(operationData)`, where the solver liquidates and unwinds;
   3. requires the callback to pay `payBid{value: bidAmount}` within `BID_PAY_GAS_LIMIT = 100,000` gas.
4. Bids flow to the protocol's `oevCollector` (a Gnosis Safe). The split between RedStone and the protocol is UNVERIFIED on chain.
5. **Loser economics.** Losing solvers pay nothing on chain. The auctioneer's gas is reimbursed from solver deposits (`GAS_OVERHEAD`).

That is why APEX's engine defaults to a small `revert_gas_usd`, and why the Atom path is cheaper per attempt than a public priority-gas auction (PGA).

### 2.3 Pyth Express Relay

Pyth is a pull oracle: prices are published off-chain (Hermes) and posted on chain by whoever needs them.

- **How it works.** A protocol that integrates Express Relay gates its liquidation entry point behind a *permission key*. Searchers submit bids for that key to the Express Relay auction server. The winning bid's transaction goes through the Express Relay contract, which grants the permission for that transaction and collects the bid for the protocol (and relayer).
- **HyperEVM status.** No Express Relay integration is known on HyperEVM (UNVERIFIED).
- **The live risk instead.** G §7.1 found Pyth-backed HypurrFi feeds days stale, and a permissionless 0-wei Pyth push accepted. A stale *pull* feed is a race, not an auction. The radar's `pull_vs_onchain` drift and `oracle_stale` severity exist to detect exactly that.

### 2.4 Chainlink SVR (Smart Value Recapture)

Chainlink is a push oracle.

- **How it works.** With SVR, the DON's price report is sent through a private order-flow auction, where searchers bid to backrun the update with liquidations. It works alongside a public transmission path as a fallback. Recaptured value is shared between the protocol and Chainlink.
- **Status.** The exact split, the fallback delay and the venues are outside this repo's evidence (UNVERIFIED). SVR is not known to run on HyperEVM.
- **In the engine.** A `chainlink_ref` source is accepted, as an on-chain oracle kind, for future multi-chain radar use.

### 2.5 Comparison

| | RedStone Atom | Pyth Express Relay | Chainlink SVR | Public PGA (no auction) |
|---|---|---|---|---|
| Oracle model | push adapter, whitelisted updater | pull; protocol-gated permission | push; private transmission | any |
| Who orders the update | auction winner, inside the Atom Executor tx | auction winner holds the permission key | auction winner backruns the update | highest priority fee |
| Bid currency | native HYPE (`payBid`) | protocol-defined | auction-defined | burned priority fee |
| Loser cost | ~0 (off-chain) | ~0 (off-chain) | ~0 (off-chain) | reverted gas × bid per gas |
| HyperEVM today | **live** (Morpho, HyperLend) | not known (UNVERIFIED) | not known (UNVERIFIED) | live; the public remainder of F §5 |
| APEX access | solver API key + deposit + callback adapter (owner decision) | n/a | n/a | sealed v2.1 kit as is |

---

## 3. HyperEVM and HyperCore facts the design must respect

1. **Ordering.**
   - Small blocks come about every second, with a 3M gas cap. Big blocks come about every minute; a sending address chooses big blocks with `evmUserModify`.
   - In-block order follows the burned priority fee, and there is no public mempool to watch (C).
   - An OEV callback must therefore fit a small block: the median liquidation is 806k gas, plus 100k gas for paying the bid.
2. **Two oracle planes.**
   - HyperCore perps use the validator-published oracle (`oraclePx`) and mark (`markPx`) seen in `metaAndAssetCtxs`.
   - HIP-3 builder markets use their deployer's oracle.
   - HyperEVM lending (Morpho, HyperLend) uses RedStone adapters. Felix liquidations are a direct keeper call (`TroveManager.liquidate`, G); its feed is not characterized here.
   - These are different prices on different clocks. The radar keeps them as separate *sources* (`hyperliquid_oracle`, `hip3_oracle`, `redstone_ref`) and never assumes one equals another.
3. **No atomic Core↔EVM.** CoreWriter is asynchronous (A), so a liquidation's unwind must close on HyperEVM pools in the same transaction. Hedging on HyperCore is a separate, non-atomic leg; it is out of scope here and would be a Lane B execution change.
4. **Clocks** (GROUND_TRUTH §6.1, constitution).
   - A quote has a publisher time and a receipt time, and the two are never mixed.
   - Freshness is judged on one clock per evaluation. The CLI stamps Hyperliquid contexts with their receipt time because the payload carries no publish time.
   - The fast path must record both times and alarm on skew.

---

## 4. Target architecture

### 4.1 Planes and isolation (non-negotiable)

| Plane | Holds | Never touches |
|---|---|---|
| **A. APEX trading** (HyperCore unified account) | APEX's own perps/spot | the solver key, Intafaced addresses |
| **B. APEX OEV solver** (new, Lane B) | one dedicated solver EOA, its Atom deposit (≤ owner cap), a native-HYPE bid float (≤ daily bid cap), the callback adapter | plane A keys, any customer funds or orders |
| **C. Intafaced builder-fee plane** | Intafaced's standard-mode builder-fee address | — APEX never reads its customer orders and never routes through it |

- **Radar product** (terminal and licensable SaaS, pillars 3–4): it publishes only aggregated public data, such as quorum, drift, cliffs and anonymized synthetic or public position aggregates. It never shows customer identity, and `position_id` refuses 40-hex address-like labels.
- **Viewer isolation.** Any owner-only detail, such as opportunity-level bid sizing, is served through `OWNER_ONLY` routes (Lane B `apex/app/server.py`; not part of this PR).

### 4.2 Fast-path ingestion (Tokyo VPS + private HyperEVM RPC)

- **Host.** The kit's existing `mev_bot/setup_tokyo_vps.sh` target region. Hyperliquid's public API is commonly reported as Tokyo-hosted; measure the RTT, don't assume it.
- **Feeds, all read-only.** Each feed carries a publisher timestamp where the venue provides one, plus a monotonic receipt timestamp.

  | Feed | Transport | Used for |
  |---|---|---|
  | Hyperliquid core + HIP-3 | WebSocket `activeAssetCtx` / `allMids`; `metaAndAssetCtxs` snapshot on reconnect | `oraclePx`, `markPx` |
  | Pyth | Hermes SSE stream | price + confidence |
  | Binance / Bybit / OKX | WebSocket `bookTicker` | mids, converted from USDT to USDC with the concurrent USDCUSDT mid (E: the raw +12 bp gap is the stablecoin basis, not dislocation) |
  | HyperEVM | private RPC: WebSocket `newHeads`, `eth_call` against latest state; Multicall3 batches only | Morpho `position()` and HyperLend `getUserAccountData` for the watched book, refreshed each block |
  | RedStone | the Atom auction stream itself (plane B, owner-approved key only) | opportunity notices |

- **RPC hygiene** (F §2): never pin historical state on an endpoint that ignores block tags; never batch on per-item-rate-limited endpoints; refuse to run when Σ position debt ≠ market `totalBorrowAssets` (+ accrual).

### 4.3 Engine (reference = `apex/oev_oracle_engine.py`)

The live fast path is a port of the reference math. It is not a new model. It must reproduce `snapshot_sha256` byte-for-byte on recorded frames before promotion (gate G4).

- **Quorum per asset.**
  - Fresh quotes satisfy `0 ≤ age ≤ 15 s`; the minimum quorum is 2.
  - The exact `Decimal` median is the quorum mid. Sources more than 35 bp from it are outliers, and the trimmed consensus uses the rest.
  - Dispersion bands: WARN at 25 bp or more, CRIT at 75 bp or more.
  - `oracle_lag_ms` = slowest on-chain oracle age − fastest pull/CEX age. CRIT above 10 s, or when an on-chain oracle is stale.
  - Future-dated, `NaN`/`Inf`/`bool`/float, non-positive, unknown-source and wide-confidence (> 50 bp) quotes are rejected and counted.
- **Health.** `HF = qty·px·lltv / debt_usd`, evaluated at the consensus price, which is the price the next push is expected to publish.
  - A position is liquidatable iff `qty·px·lltv < debt_usd`. This is exact, with no division.
  - `oev_unlock` means liquidatable at consensus but not at the on-chain median: the position the next push unlocks.
- **Trigger index.** For each collateral asset, keep positions sorted by `liq_price = debt/(qty·lltv)`. A tick at price `p` triggers exactly the positions with `liq_price > p`: an O(log n) search plus the number of triggered positions. Re-index on each block's position refresh.
- **Shock ladder.** Shocks are 0, −2, −5, −10, −15, −20 and −30%. Each level reports cumulative and new counts, debt at risk, liquidatable debt (close factor, capped by collateral), seizable collateral and gross bonus, in total and per protocol. This is the pre-positioning signal: which pools and routes must be warm before a cascade.

### 4.4 Latency budget: tick to signed bid < 50 ms (p99)

| Stage | Budget | Notes |
|---|---|---|
| Feed arrival (WebSocket, Tokyo) | ≤ 15 ms | measure per venue; drop a feed whose p99 exceeds its budget |
| Decode + quorum update | ≤ 1 ms | incremental median over ≤ 16 sources |
| Trigger index lookup + HF | ≤ 1 ms | in-memory; positions refreshed per block |
| Exit route quote | ≤ 5 ms | cached pool state ≤ 1 block old; precomputed path set per (collateral, debt) |
| Profit simulation | ≤ 20 ms | `eth_call` on the private RPC with the minProfit = MaxUint256 trick (the sealed kit's own method), or a pre-simulated cache keyed by (position, price bucket) |
| Bid computation + signature | ≤ 5 ms | pure bid rule (section 5), deterministic bid id |
| Submit to auction / RPC | ≤ 3 ms | persistent connection |
| **Total** | **≤ 50 ms** | `apex_pipeline_latency_ms = 50` is this design budget, not a measurement |

An Atom round lasts ~300–400 ms, so a 50 ms pipeline has ~300 ms of slack (`redstone_vs_apex_latency_edge_ms = 350 − 50`). Inside an auction, latency buys *participation*, not victory: the price wins. In a public PGA race, latency decides N+1 placement.

### 4.5 Contract interface (compatible with sealed v2.1, no bytecode change)

The sealed `ApexAtomicFlashExecutor` cannot be an Atom `operationCallback` directly (G §1.3):

- its entry points are `onlyExecutor` (operator or owner);
- profit is swept to `treasury` inside `_settle`, so nothing is left to pay `payBid` from;
- it has no `payBid` path.

**Recommended (Option A): a thin adapter plus a second deployment of the identical sealed bytecode.**

1. Deploy a second v2.1 executor from the exact sealed bytecode (verified against `mev_bot/launch_lock.json`), with `operator = ApexAtomCallbackAdapter`. The v2.1 instance the keeper uses is untouched, and no source or bytecode changes.
2. The adapter is a new Lane B contract (not written in this PR). Its interface, as a sketch:

```solidity
// SPDX-License-Identifier: UNLICENSED  -- design sketch, not deployed, not compiled
interface IApexAtomCallbackAdapter {
    // Called only by the protocol's Atom Executor, inside its execute(...) transaction,
    // after the signed price update has been applied.
    function onAtomOperation(bytes calldata operationData) external;

    // Owner-only funding of the native-HYPE bid float; balance never exceeds dailyBidCapWei.
    function fundBidFloat() external payable;
    function withdrawBidFloat(uint256 amountWei) external; // to owner only
    function pause() external;                              // owner or guardian; blocks new operations only
}

struct AtomOperation {          // abi-encoded in operationData; keccak256 committed in the solver signature
    uint8   path;               // 5 = Morpho Path E (executeMorphoLiquidation), 3 = HyperLend Path C (executeAaveLiquidation)
    bytes   executorCall;       // exact calldata for the sealed v2.1 executor (market, borrower, size, swap steps)
    uint256 minProfit;          // >= ceil((bidUsd + minNetUsd) / loanTokenUsd) in loan-token units
    uint256 bidAmountWei;       // equals the auction bid; <= perTxBidCapWei and <= dailyRemainingWei
    uint64  deadlineBlock;      // the operation is invalid after this block
    bytes32 bidId;              // sha256(chainId, adapter, path, market, borrower, oracleRound, nonce)
}
```

3. The flow inside one Atom transaction:
   1. The Atom Executor pushes the price.
   2. It calls `adapter.onAtomOperation(data)`.
   3. The adapter checks `msg.sender == ATOM_EXECUTOR` (immutable), `block.number ≤ deadlineBlock`, `!usedBidId[bidId]`, `bidAmountWei ≤ perTxCap`, and `dailySpent + bidAmountWei ≤ dailyCap` (counters keyed by `block.timestamp / 1 days`).
   4. It calls the executor with `executorCall`. The sealed executor enforces `profit ≥ minProfit` or reverts, and sweeps profit to treasury.
   5. It pays `ATOM_EXECUTOR.payBid{value: bidAmountWei}(bidAmountWei)` from its float, within 100k gas.
   6. It marks `usedBidId` and adds to `dailySpent`.
   - A revert anywhere reverts the whole Atom transaction: no liquidation and no bid paid.
4. **Invariants**, each of which needs a property test in gate G2:
   - **I1.** Only the Atom Executor can call the adapter; only the adapter, and the owner as v2.1 already allows, can call the second executor.
   - **I2.** The bid is paid only in a transaction where the sealed executor's `profit ≥ minProfit` held, and `minProfit` covers the bid plus the minimum net at the committed price.
   - **I3.** `bidAmountWei ≤ min(perTxCap, dailyCap − dailySpent)`, the adapter balance stays ≤ `dailyCap`, and the float can only be withdrawn to the owner.
   - **I4.** `bidId` is single-use: lookup first, never resend.
   - **I5.** Approvals are zero after every call, which v2.1 already enforces.
   - **I6.** No customer funds, no Intafaced addresses, no plane-A keys.
   - **I7.** `pause()` only blocks new operations. The adapter holds no positions, so there is never a risk reduction to block.

**Option B: a v2.2 executor with a native Atom callback.** It is cleaner, but it means editing and resealing the MEV kit, which needs the owner's explicit yes plus evidence (AGENTS.md: `mev_bot/` and `contracts/` are sealed Lane B, and `mev_bot/launch_lock.json` is a protected file). Not recommended until Option A has forward evidence.

### 4.6 State transitions and failure modes (off-chain solver)

States: `IDLE → WATCHING → TRIGGERED → SIMULATED → BID_SUBMITTED → {WON_EXECUTED | LOST | EXPIRED} → IDLE`, plus `HALTED`, which only an owner action leaves.

| Failure | Detection | Response |
|---|---|---|
| Crash after `BID_SUBMITTED` | durable journal (fsync + `os.replace`) of the `bidId` before submit | on restart, look up `bidId` on chain and in the auction status; never resubmit blindly |
| Feed disconnect / stale stream | quote age > `max_quote_age_ms`; quorum lost | `NO_QUORUM`, so no bids for that asset (fail closed) |
| Clock skew | future-dated quotes; receipt-vs-publisher drift alarm | WARN; a persistent skew halts bidding |
| Stale pool state (stale book) | pool snapshot more than 1 block old at simulation | do not bid |
| Partial liquidation | Morpho `seizedAssets` fixes the swap input; Aave v3 default close factor 50% (100% under HF 0.95; confirm for HyperLend) | size from the cost curve (F §8); accept a partial fill and re-scan next block |
| Revert after winning | receipt status | count toward the breaker; 3 consecutive → `HALTED` (v2.1 keeper default) |
| Budget exhaustion | daily bid or gas budget (persisted across restarts) | stop bidding until the next UTC day; the radar keeps running |
| Oracle disagreement | `dispersion_bp ≥ 75` or `oracle_lag_ms > 10 s` | CRIT; bid only on trimmed consensus with `min_quorum ≥ 3` (gate G3) |

---

## 5. Priority-bid game theory and guardrails

### 5.1 Why competitors bid 75–88%

An Atom round is a sealed-bid first-price auction. Assume N symmetric risk-neutral solvers whose private values (the net after their own costs) are i.i.d. uniform on [0, V]. The Bayes–Nash equilibrium bid is then:

```
b(v) = (N − 1) / N · v
```

For N = 4 to 8 that is 75–87.5% of value, which matches the measured 75–88% bid share (G §1.3) with the 6–8 observed solvers. The residual surplus per auction is `v / N`, shared among N solvers who each win 1/N of the time.

### 5.2 APEX's rule and its consequence

The engine mirrors `mev_bot/keeper_engine.mjs` `priorityBid`:

```
max_bid_usd      = min(pre_bid_net_usd × max_bid_share, max_bid_usd_cap)     share 0.30 (hard max 0.50), cap $250
priority_bid_usd = min(max_bid_usd, daily_bid_cap_usd − spent_today)         daily cap $250
expected_ev_usd  = win_prob × (pre_bid_net_usd − priority_bid_usd) − (1 − win_prob) × revert_gas_usd
viable           ⇔ liquidatable ∧ pre_bid_net_usd > 0 ∧ expected_ev_usd > min_net_profit_usd ∧ budget not exhausted
```

- A 30% bid against competitors at 75–88% wins only when they are absent. On HyperEVM that means almost never on Morpho or HyperLend Atom flow.
- The $250 per-transaction cap binds on any opportunity with more than $833 of net. On a $10k-bonus cascade liquidation, the competitive bid is ~$8k.
- So `win_prob` for the Atom path under the current caps should be treated as ≈ 0 for contested auctions. The engine's `outbid_by_competitors` flag (`gross_bonus × competitor_bid_share > priority_bid`) marks every such case.

### 5.3 What raising the cap would buy (illustrative, per $10,000 of pre-bid net)

| Bid share | Bid | Net if won | Plausible win rate vs 6–8 solvers | EV per auction |
|---|---|---|---|---|
| 0.30 (today) | $3,000 → capped $250 | $9,750 | ~0 (contested) | ~$0 |
| 0.80 | $8,000 | $2,000 | ~1/7 | ~$286 |
| 0.88 | $8,800 | $1,200 | ~1/4 | ~$300 |

The win rates are assumptions, not measurements.

- **The lesson.** Competing in Atom is a thin-margin, high-volume business. Its value is participation on cascade days, not edge per trade.
- **The recommendation.** Do not raise the cap from a table like this. First run the radar forward as a registered paper trial (section 7). It should record each Atom liquidation's revealed bid share and each would-be APEX bid. The owner then decides from forward data.

### 5.4 Guardrails, unchanged from v2.1 and enforced off-chain and on-chain (adapter I3)

- **Bid limits.** Share ≤ 0.30 (hard 0.50), ≤ $250 per transaction, ≤ $250 per UTC day. The day's spend is counted as soon as a bid is committed (worst case: every bid wins), as `build_oev_snapshot` does.
- **Revert breaker.** 3 consecutive reverts. Daily gas budget 0.5 HYPE. Both are persisted across restarts.
- **Never bid** on a `NO_QUORUM` or CRIT-lag asset unless `min_quorum ≥ 3` and the trimmed consensus agrees with ≥ 2 fast sources.
- **Public PGA path** (the v2.1 keeper, unchanged): losers burn `gasUsed × (base + priority)`. `revert_gas_usd` must be set from the measured revert rate. C §3.2 shows top bots with 48–96% revert shares in samples.

---

## 6. Radar and terminal product (pillars 3–4)

- **Snapshot.** `python -m apex.oev_oracle_engine --out state/oev_oracle.json` writes `apex.oev_oracle.v1`. The write is atomic: temp file, fsync, `os.replace`. All Decimals are written as strings, keys are sorted, and `snapshot_sha256` covers the canonical JSON.
- **Fields:**
  - `oracle_quorum[]`: per-asset severity, consensus, outliers, dispersion, lag, drift.
  - `liquidation_cliffs`: positions, shock ladder, rejections.
  - `oev_opportunities[]`: ranked by EV descending, then `position_id`.
  - `summary`: status, assets monitored, max dispersion, liquidatable now, −20% cliff bonus, top EV, daily bid spent.
  - `errors[]`.
- **Live mode** reads only public Hyperliquid `metaAndAssetCtxs`, for core and the HIP-3 DEXes. Pyth/CEX/RedStone sources enter through the pure API from the fast path.
- **Offline.** `--offline-sample` is fully synthetic and deterministic.
- **Licensing.** The radar shows public, aggregated market structure: oracle drift and liquidation cliffs by protocol. Opportunity-level bid sizing is owner-only.
- **Causality.** `oev_digest_series` passes `apex.replay_harness.prove_causality` (truncate, shuffle, reverse, negate and perturb the future: the prefix digests are unchanged). A deliberately leaky variant is caught.

---

## 7. Research discipline

- No edge is claimed here. The economics are formulas over assumptions (`win_prob`, `competitor_bid_share`, `slippage_bp`), labelled as such in `OEVConfig`.
- Before any capital decision, register a trial in `docs/pending/oev_atom_shadow.md`. The registration must state:
  - the rule: bid when viable under the frozen config;
  - the control: the same snapshots with a randomized trigger time;
  - the metric: realized vs. modelled bid share, and would-be EV against the actual winner's revealed bid;
  - the bar;
  - the holdout.

  The main agent then merges it and raises `REGISTRY_TRIALS`. Agents never edit `docs/HL_EDGE.md` or `apex/trials.py`.
- Forward shadow first, with verdicts only at the registered checkpoints. Cascade days dominate the totals (F: the top 10 days were 61% of a year's bonus), so a short window is selection, not evidence.

---

## 8. Mapping to code (this PR)

| Concern | Function / constant |
|---|---|
| Quorum, outliers, lag, drift, severity | `evaluate_oracle_quorum`, `evaluate_all_quorums` |
| HF, liq price, shock ladder, `oev_unlock` | `simulate_liquidation_cliffs` |
| Morpho LIF from LLTV | `morpho_liquidation_incentive_bp` |
| Auction economics + bid rule | `score_oev_auction`, `OEVConfig` (`max_bid_share`, `max_bid_usd_cap`, `daily_bid_cap_usd`) |
| Canonical snapshot + integrity | `build_oev_snapshot`, `verify_snapshot` |
| Causal replay with day-budget state | `evaluate_oev_series`, `oev_digest_series` |
| Read-only CLI and atomic write | `main`, `fetch_hyperliquid_quotes`, `load_positions_json` |
| Safety flags | `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, no `apex.live`/`mev_bot` imports |

---

## 9. Lane B promotion gate (all required, in order; each item needs evidence in the PR)

- [ ] **G0. Owner decisions recorded.** The owner explicitly approves each of these, naming the action and the target:
  - contacting RedStone and obtaining a solver API key;
  - the deposit amount (≥ 0.1 HYPE, owner-set cap) on each Atom executor;
  - the bid-float cap;
  - the bid-share rule (stay at 0.30 or change it).
- [ ] **G1. Fork tests.** Run on a HyperEVM fork pinned to a block with a real Atom liquidation:
  - replay the real `execute(...)` with the adapter as `operationCallback`;
  - assert the liquidation, the profit ≥ minProfit, the `payBid` amount, and zero residual approvals and balances;
  - cover a Morpho Path E case and a HyperLend Path C case.
- [ ] **G2. Invariant and property tests** for I1–I7: non-Atom caller reverts; bid above cap reverts; daily-cap rollover; reused `bidId` reverts; profit below minProfit reverts the whole transaction; pause blocks new operations; gas for `payBid` stays under 100k.
- [ ] **G3. Off-chain solver tests.** Deterministic simulation of the state machine in section 4.6:
  - crash at each state;
  - disconnect;
  - stale book;
  - partial liquidation;
  - idempotent restart via `bidId` lookup;
  - breaker trip;
  - budget persistence.
- [ ] **G4. Parity.** The fast-path port reproduces `snapshot_sha256` from `apex/oev_oracle_engine.py` on ≥ 1,000 recorded frames, and `prove_causality` passes on the same frames.
- [ ] **G5. Sealed-kit integrity.** The second executor's runtime bytecode hash matches `mev_bot/launch_lock.json`, and `verify_launch_lock.mjs` passes. Zero diffs under `mev_bot/` and `contracts/` unless Option B is separately approved.
- [ ] **G6. Isolation.** A new solver key is stored like the other secrets, never in the repo. No plane-A or Intafaced addresses appear in config. `python -m apex.security_audit --root .` reports 7/7 PASS.
- [ ] **G7. CI and review.** A dedicated `lane-b` PR (< 300 LOC target, no Lane A code mixed in) with a green `Fast Gate (Security, JS, Live & UI)`, at most one focused external review, then owner sign-off.
- [ ] **G8. Forward evidence.** The registered shadow trial (section 7) reached its checkpoint before any non-zero bid float is funded.

---

## 10. Open questions (UNVERIFIED; ask or measure, do not guess)

- RedStone Atom solver onboarding: commercial terms, KYC, latency SLA, the protocol/RedStone OEV split.
- Whether Morpho curators or HyperLend can add a second OEV route, or allow-list other updaters.
- Pyth Express Relay and Chainlink SVR availability on HyperEVM.
- Tokyo VPS RTT to the Hyperliquid API, the private HyperEVM RPC, and RedStone's auction endpoint.
- Revealed per-auction bid distributions beyond G's top-27 sample (needed to fit N and value dispersion).

## References

- [docs/research/mev/README.md](../research/mev/README.md): the six-track summary.
- [F_morpho_liquidation_map.md](../research/mev/F_morpho_liquidation_map.md): cliffs, the bundler share, the simulation of `executeMorphoLiquidation`.
- [G_flashloan_round2.md](../research/mev/G_flashloan_round2.md): Atom executor verification, bid shares, onboarding.
- [C_competitor_census.md](../research/mev/C_competitor_census.md): ordering, priority fees, liquidation mechanics.
- `docs/GROUND_TRUTH.md` §0, §2, §6: clocks, causality, engineering mandates.
- `mev_bot/keeper_engine.mjs` (`priorityBid`, `Breaker`) and `contracts/ApexAtomicFlashExecutor.sol` (Paths C and E): read-only references; sealed.

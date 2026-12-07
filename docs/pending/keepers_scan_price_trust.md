# keepers_evm: scan-derived prices reach an armed plan only from a canonical block

Status: **built (W68, Lane B, ships disarmed)**. Branch `w68/keepers-scan-price-trust`, base `feat/agent-desk` 78baa706
(contains #731, #755, #768). Write-up moved from the parked branch `w68/keepers-head-plausibility` and updated to
describe what was built.

## Review round 2 (Gemini REQUEST_CHANGES on head 5123def7)

Each finding was reproduced as a test in `keepers_evm/test/unit/w68_scan_price_trust_r2.test.mjs` (15 tests, all 15
fail on 5123def7, all pass now).

- **F1 [P1] the ETH/USD block skipped the freshness gates.** Every historical block is canonical, so a stale price
  block (block 10,000,000, or a lagging backup 48 s old, at $200/ETH) passed the hash proof, set the breaker divisor,
  bypassed `ETH_USD_UNVERIFIED` and let a $7.56 revert be charged $0.504 (breaker escape). Now an extra block passes
  the same gates as a plan's block: its chain's head is read in the same round (even with no plan there), and it is
  proven only with no unreadable head, no failed scan of its chain, `−1 ≤ signerHead − number ≤ 3`, then canonical
  (`extraRefused` names the reason; `ETH_USD_UNVERIFIED` carries it). The divisor also moves only AFTER the cycle's
  reconciliation (`executePlans`), so a revert settled now is charged at the price verified when it was sent.
- **F2 [P1] non-L1 armed chains.** The scanned ETH/USD that may move the divisor comes only from a chain the session
  probes: chain 1 when armed, else Base 8453 (its own feed, proven on 8453's signer URLs; `runKeeperCycle` now passes
  `basePriceUsdWad` / `basePriceAt`). An L1 read in a session without chain 1 is ignored, never "unverified". A plan
  on a chain the session does not arm is refused alone (`CHAIN_NOT_ARMED`) instead of refusing every plan as
  `SCAN_SIGNER_HEAD_UNREADABLE`. **Breaker per chain:** `recordRevert` prices each chain's gas in its own token
  (`keeperNativeUsdResolver`): ETH-gas chains (1, 8453, 42161, 10, 130, 480, testnets) the proven ETH/USD, else
  `KEEPER_NATIVE_USD_<chainId>`, else `KEEPER_NATIVE_USD` (ETH-gas chains, or the single armed chain); $5,000 only as
  the last-resort fallback. **New armed preflight** `ARMED_CHAIN_NEEDS_NATIVE_USD`: an armed chain without a scanned
  ETH/USD feed (ETH-gas chains) or its own price (any other chain) refuses `KEEPER_LIVE_ARMED=1` before any I/O.
- **F3 [P1] forwarded plans now carry `minBlockNumber = max(minBlockNumber, pricedAtBlock)`.** The signer's active
  endpoint on a fork at N-1 (null for N, counted missing) is `HEAD_BEHIND_PLAN` and the signer asks its other
  endpoints in parallel; nothing is simulated on the fork. **Decision:** a null answer stays "missing", not a
  contradiction, even from a provider whose head is at or past the block: load-balanced and pruned replicas answer
  null for blocks they have a moment later, so one flaky provider could veto every plan. Safety rests on the 2
  distinct confirmations plus the minBlockNumber floor.
- **F4 [P2] the probes prove their chain id.** Each probe is `createLiveReadRpc([url], { chainId, now })` (chain
  checked on a 30 s TTL, pre-verified in the background at session open), and `readCanonicalBlockHashes` also asks
  `eth_chainId` in the SAME parallel round as the block reads (a URL rerouted after its last check is no answer, never
  a contradiction). Each read is `callAt(0, …)`: no single-URL 150 ms retry pause.
- **F5 [P2] malformed inputs refuse.** (a) A scanner result naming a block without a usable (number, hash) pair is
  unbound (`SCAN_BLOCK_HASH_UNBOUND`), never re-stamped; under a static price it carries no block. (b) A block object
  with a missing or malformed number contradicts the block (`SCAN_BLOCK_NOT_CANONICAL`).
- Latency (same bench, 20-30 ms mock RPCs): gate p50 31.0 ms (base 31.0, round 1 31.0); execute p50 354.0 ms (base
  353.5, round 1 354.6). Requests per cycle 20 -> 22.1 (one `eth_chainId` per signer provider, same round): 0 added
  sequential round trips.

## The gap (pre-existing at #731 head e45980b2, unchanged until this PR)

1. **`openScan` admits a fork that stays within every clock's tolerance.** A head no more than `FUTURE_SKEW_S` (15 s)
   ahead of the wall clock and every `Date`, whose number fits its timestamp, cannot be told from the chain's tip. The
   head-trust layer judges a head's time and number, never its state (the #731 residual). In the deterministic grid
   (`head_plausibility_grid.mjs`, 29,760 scenarios) a cold-start fork 8 s / 14 s ahead is admitted in 380 / 320 of 620
   scenarios per chain.
2. **The fork passed the armed head gate.** `signerHeadGate` checked only the plan's `pricedAtBlock` NUMBER against
   the signer's own head (`[signerHead - 3, signerHead + 1]`), never the scan block's HASH.
3. **The plan was priced on the fork's state**: the ETH/USD feed (`ethPriceUsdWad`, also the breaker's USD divisor
   `state.ethUsdWad`, set BEFORE the gate), PegKeeper `estimateCallerProfit`, Sky auction prices, cascade sizing.
4. **The signer's honest simulation did not catch it.** It proves the call executes on the real chain, not that the
   price used to judge it is the chain's. A net-losing plan that does not revert is signed.

Reviewer repro (Gemini 1B, ported to base as `w68_scan_price_trust.test.mjs` "armed fork repro"): the primary scan
RPC is down, the BACKUP scan RPC serves a consistent fork (one block ahead at +8 s, or at the same height) priced at
ETH = $200; the two signer RPCs are honest. The PegKeeper reward is 5 LP ($5): 0.025 ETH at the fork's price, which
clears the gas budget, but 0.0017 ETH at the real $3,000 (the honest-chain control shows the scanner itself skips it
there). Run against base 78baa706: `BROADCAST`, 1 bundle to the relay (target block 22000001) in both variants. This
PR: 0 bundles, `SCAN_BLOCK_UNCONFIRMED` (fork ahead) / `SCAN_BLOCK_NOT_CANONICAL` (fork at the same height).

## Design (written before code)

### Objects

- **Scan block** `B = (chainId, number, hash)`: the one block a cycle scan of a chain is pinned to; every scan-derived
  input (ETH/USD, PegKeeper reward, Sky auction state) was read at `B` (attested in-batch, #731).
- **Plan binding** `(pricedAtBlock, pricedAtBlockHash)`: carried by every plan that reaches `signerHeadGate`.
  - keeper plans (PegKeeper, Sky bark / redo, owner `sky_clipper_take`): all are converted to wei with the cycle's
    ETH/USD reading, so they bind to the ETH/USD read's block `(ethOracle.blockNumber, ethOracle.blockHash)`. A scanner
    result on another block than the price's leaves the plan unbound. With an operator static price override (no read)
    they bind to their scanner result's block, else the chain's cycle scan block.
  - cascade plans: the source's `(pricedAtBlock, pricedAtBlockHash)` pair from the same place (candidate, livePlan or
    batch; a Sky Clipper snipe also `input.currentBlockHash`).
  - backrun / multi-hop plans: `src.pricedAtBlockHash` next to `src.pricedAtBlock`.
- **Canonical proof** of `(n, h)` on chain `c`: `eth_getBlockByNumber(n, false)` sent to every signer read URL of `c`
  (`headProbes`, one client per URL), keyed by `rpcProviderKey(url)`.

### State transitions (per armed cycle, per chain with a plan to forward)

```
plans ──► [static checks: chain id, SCAN_FAILED, pricedAtBlock, pricedAtBlockHash, targetBlock] ──► pending
pending ──► ONE parallel round per chain: readMaxSignerHead (SIGNER_HEAD_BATCH)  ‖  eth_getBlockByNumber(n) for each
            distinct n (plans + the ETH/USD price block) on every probe
        ──► [number window: AHEAD / DRIFT / TARGET_*] ──► [canonical proof] ──► forward
canonical proof(n, h):  any answer with another hash / number  -> SCAN_BLOCK_NOT_CANONICAL
                        < 2 DISTINCT providers answered (n, h)  -> SCAN_BLOCK_UNCONFIRMED (missing, error, one host)
ETH/USD divisor:        price block proven canonical (or operator static price) -> state.ethUsdWad := price
                        otherwise state.ethUsdWad keeps the last VERIFIED value
forward ──► (a scan price was offered, not proven, and state.ethUsdWad == null) ? refuse all: ETH_USD_UNVERIFIED
        ──► session.executePlans(forward)
```

`session.executePlans` is always called (with `[]` when everything is refused) so reconciliation, settlement and the
breaker keep running.

### Invariants

1. No plan reaches `session.executePlans` unless its `(pricedAtBlock, pricedAtBlockHash)` was answered identically by
   at least two distinct signer providers and contradicted by none, in the same cycle.
2. `state.ethUsdWad` (the breaker's USD divisor) only ever holds a price whose block passed invariant 1's proof, or an
   operator static price. A fork's price never becomes the divisor.
3. No plan is forwarded in a cycle whose scan price is unproven while no verified divisor exists yet. (A cycle with no
   scan price at all, e.g. a cascade-only deployment with no ETH scan, keeps the existing behaviour: the breaker charges
   at the operator's configured native price, `KEEPER_NATIVE_USD` fallback, never at a read.)
4. The proof adds **zero sequential round trips**: its reads go out in the same `Promise.all` as the signer head batch.
   Cycles with nothing to forward send nothing new.
5. Risk reduction is never blocked: the gate only filters plans that open risk; HALT files, the breaker, reconciliation,
   receipt settlement and revert charging (`recordRevert`, which falls back to the configured native price when no
   verified divisor exists, never skips a charge) run exactly as before.
6. No plan is rewritten: forwarded exactly as planned, or refused with a coded reason.

### Failure modes

| failure | result |
| --- | --- |
| scan RPC serves a consistent fork inside every clock tolerance | hash differs on the honest signer hosts: `SCAN_BLOCK_NOT_CANONICAL` |
| scan block not yet on the signer hosts (`pricedAtBlock = signerHead + 1` race) | `null` answers: `SCAN_BLOCK_UNCONFIRMED`, one missed cycle |
| honest reorg of the scan block | hash differs: `SCAN_BLOCK_NOT_CANONICAL` (the price came from orphaned state) |
| one signer host down / erroring | counts as no answer; still forwards if 2 others confirm |
| only one distinct signer provider configured (two URLs, one registrable domain) | `SCAN_BLOCK_UNCONFIRMED` |
| a signer host answers another hash or number | `SCAN_BLOCK_NOT_CANONICAL` (fail closed, even if two others agree) |
| plan without `pricedAtBlockHash` (external cascade / multi-hop source) | `SCAN_BLOCK_HASH_UNBOUND`, before any I/O |
| head read unreadable | `SCAN_SIGNER_HEAD_UNREADABLE` (unchanged) |
| crash / disconnect mid-gate | nothing signed; the next cycle re-reads everything (the gate holds no state) |
| ETH/USD block unproven, no earlier verified price | every plan refused `ETH_USD_UNVERIFIED`; reconciliation still runs |
| ETH/USD block unproven, an earlier verified price exists | the divisor keeps the earlier price; plans bound to the unproven block are refused by the proof |

## What was built

- `keeper_runner.mjs`
  - `signerHeadGate({ plans, scanHeads, readHead, readBlockHashes, extraBlocks })`: new `SCAN_BLOCK_HASH_UNBOUND`
    static check; head batch and canonical-block reads in one parallel round per chain; new refusals
    `SCAN_BLOCK_NOT_CANONICAL` / `SCAN_BLOCK_UNCONFIRMED` after the unchanged number-window checks; returns
    `canonical` (the `chain:number:hash` keys proven this cycle). No `readBlockHashes` -> every plan unconfirmed.
  - `readCanonicalBlockHashes(probes, numbers)`: one `eth_getBlockByNumber(n, false)` per (probe, n), all parallel.
  - `openKeeperLive`: one read client per signer URL tagged with its `rpcProviderKey`; keeper plans bind to the
    ETH/USD read's block (PegKeeper, Sky, `sky_clipper_take`); `state.ethUsdWad` moves only after the proof;
    `ETH_USD_UNVERIFIED` fail-closed.
  - `runKeeperCycle` passes `ethPriceAt` (the oracle read's block, or `STATIC`) and `scanBlocks` (number + hash).
  - cascade and backrun / multi-hop planners carry `pricedAtBlockHash` paired with `pricedAtBlock`.
- PegKeeper (Part D): every armed PegKeeper plan is bound to the price block, which is the scan block its
  `estimateCallerProfit` / virtual price / reward price were read at (scanners refuse a price from another block,
  `ethPriceBlockHash`). The canonical proof therefore authenticates the reward estimate too; no extra read.
- Part E (pin simulation to the verified head hash): already done by #755 / W68 round 6 — every simulation and
  profit-gate `eth_call` is pinned to the signer's head `{ blockHash }` and `eth_estimateGas` to its number. Unchanged.

## Behaviour changes (intended)

- The one-block propagation race (`pricedAtBlock = signerHead + 1`) is refused for that cycle (`SCAN_BLOCK_UNCONFIRMED`)
  instead of admitted on trust; it forwards on the next cycle once the signer hosts have the block. Test
  `w68_review_r6` "P1-1 control" now asserts both halves.
- The stated r4 residual (one URL, the signer on the same lagging host, `openKeeperLive` driven directly) is closed:
  one provider cannot prove a block (`SCAN_BLOCK_UNCONFIRMED`). `main()` already refused that configuration.
- `live.execute` callers must pass `ethPriceAt` (runKeeperCycle does): a keeper plan with no proven price block is
  unbound and refused.
- External cascade / backrun / multi-hop sources must state `pricedAtBlockHash` (Sky Clipper snipes:
  `input.currentBlockHash`), else `SCAN_BLOCK_HASH_UNBOUND`.

## Evidence

- `keepers_evm/test/unit/w68_scan_price_trust.test.mjs` (14 tests): the armed fork repro (2 variants) and honest
  control; hash mismatch (any contradicting provider refuses, also another number or a malformed hash); a single
  provider / missing blocks / failed reads / no reader -> unconfirmed; openKeeperLive with two URLs of one registrable
  domain -> unconfirmed; the price block proven in the same round when only another chain has plans; PegKeeper binding (Part D); `sky_clipper_take` (Part C); cascade / multi-hop without a hash
  (Part C) and planner pairing; the `ethUsdWad` divisor (Part B; base charges a revert at the fork's $1, 3,000x under);
  `ETH_USD_UNVERIFIED` fail-closed; HALT + settlement + revert charging never blocked; 0 added round trips (every
  block-hash read is in flight before the head batch answers).
- Existing fixtures updated to the new contract (two signer providers, block hashes, history by number in the mocks).
- Latency (`keepers_evm/test/bench/scan_price_trust_latency_bench.mjs`, mock RPCs 20-30 ms, Windows timers):
  | path | base 78baa706 p50 / p99 | this PR p50 / p99 |
  | --- | --- | --- |
  | `signerHeadGate`, 1 plan, 2 providers (300-400 runs) | 31.0 / 31.6-31.8 ms | 31.0 / 31.6-32.2 ms |
  | full armed `execute` (gate, reconcile, simulate, sign, submit; 80-120 runs) | 351.9-353.7 / 358.1-359.7 ms | 342.6-355.1 / 358.9-371.6 ms |

  Requests per cycle 18 -> 20 (one `eth_getBlockByNumber` per signer provider), sent in the same parallel round: 0
  added sequential round trips. The spread between runs is timer noise.

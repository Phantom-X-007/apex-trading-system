# keepers_evm: scan-derived prices reach an armed plan from a near-real-time fork (pre-existing, e45980b2)

Status: **write-up only, not fixed here.** A separate Lane B follow-up. This gap was found by Gemini (cross-vendor review
of fdffe8d8, W68 head plausibility r2). It exists at the approved #731 head `e45980b2` and is unchanged by
`w68/keepers-head-plausibility`. Everything here ships disarmed.

## The gap

1. **`openScan` admits a fork that stays within every clock's tolerance.** A head no more than `FUTURE_SKEW_S` (15 s)
   ahead of the wall clock and of every `Date`, whose number fits its timestamp, cannot be told from the chain's tip.
   The head-trust layer only judges a head's time and number, never its state. This is the stated #731 residual.

   In the deterministic grid (`keepers_evm/test/unit/head_plausibility_grid.mjs`, 29,760 scenarios), a cold-start fork
   8 s or 14 s ahead (`coldFork` leadS 8 / 14, consistent number) is admitted at e45980b2 in:

   | fork lead | scenarios admitting it, per chain (Ethereum 12 s, Base 2 s, 250 ms) |
   | --- | --- |
   | 8 s | 380 of 620 |
   | 14 s | 320 of 620 |

   The counts are the same on fdffe8d8 and on this branch.
2. **The fork passes the armed head gate.** `signerHeadGate` (`keeper_runner.mjs`) checks only the plan's
   `pricedAtBlock` NUMBER against the signer's own head: it must be within
   `[signerHead - SCAN_SIGNER_MAX_HEAD_DRIFT_BLOCKS (3), signerHead + SCAN_SIGNER_MAX_HEAD_LEAD_BLOCKS (1)]`. A
   consistent fork one block ahead of the chain lands inside that window. The gate never compares the scan block's HASH
   with the signer's chain.
3. **The plan is priced on the fork's state.** Everything the scan read is pinned to the fork's block:
   - the ETH/USD feed (`ethPriceUsdWad`, `ethUsdOracle`), which becomes `live.execute({ ethPriceUsdWad })` and
     `state.ethUsdWad`;
   - PegKeeper `estimateCallerProfit`;
   - Sky auction prices;
   - cascade sizing.

   `buildKeeperLivePlans`, `attachKeeperRealizedProbes` and the signer's USD minimum-net check all use these values.
4. **The signer's honest simulation does not catch it.** The signer re-simulates every transaction at its own head on
   its own verified RPCs (two distinct hosts), so a plan that would REVERT on the real chain is refused. A plan that
   SUCCEEDS on the real chain is not refused, even when its scan-derived inputs made a net loss look profitable. The
   simulation proves the call executes, not that the price used to judge it is the chain's.

The reviewer's armed repro (ported as `w68_head_date_adversary.test.mjs` test 1B) used the fdffe8d8 `Date` bug to reach
this path. On the real chain the plan earns 5 LP-WAD at ETH = $3,000 against about $18 of gas: a net loss. The fork
says ETH = $200, so the reward looks larger than the gas. On e45980b2 and on this branch, that `Date` bug no longer gets
a fork to the signer. A fork inside the clock tolerance (point 1) still can.

## Proposed fix (follow-up PR, Lane B, `keeper_runner.mjs` and the live signer)

**A. Bind the scan block's hash at the signer (primary).** Before simulating, the signer reads
`eth_getBlockByNumber(pricedAtBlock)` from its own verified RPC set and refuses the plan when that block's hash differs
from the scan block's hash. The plan already carries the scan's block, and the scan exposes `block.hash`. New refusal:
`SCAN_SIGNER_BLOCK_HASH_MISMATCH`.

- A fork, at any lead and with any `Date`, has a different hash at that number on the honest chain, so it is refused
  outright.
- A propagation race (`pricedAtBlock = signerHead + 1`, the signer does not have the block yet) is refused for this
  cycle rather than admitted on trust. Expected cost: at most one missed cycle in about 1 in N blocks where the scan
  host is ahead.
- An honest reorg of the scan block within the drift window is refused, which is correct: the price came from an
  orphaned state.

**B. Re-price on the signer's chain (defence in depth).** For each forwarded plan, the signer re-reads the inputs that
decide profitability at its own pinned head:

- the ETH/USD `latestRoundData` and `decimals`;
- the plan's own reward estimate (for example PegKeeper `estimateCallerProfit`).

These go in one attested Multicall3 batch (chain id, number and parent hash in-batch), and the signer recomputes net
with those values. It refuses when the scan and signer prices differ by more than a tolerance (proposed 50 bps on
ETH/USD, an exact match on the reward estimate when both read the same block), or when the recomputed net is below the
minimum.

### Latency cost (estimate; to be measured with the o1 latency meter, `o1_measured_latency.test.mjs`)

- **A:** one extra `eth_getBlockByNumber` per armed chain per cycle that forwards a plan. It can go out in the same
  round trip as the signer's existing head read (`readHead`): **+0 RTT** when sent in parallel, or +1 RTT (roughly
  30–100 ms on a hosted RPC) if done sequentially. Nothing is added on cycles that forward no plan.
- **B:** one Multicall3 `eth_call` per armed chain per cycle that forwards a plan. It can go out in parallel with the
  first simulation call: **+0 RTT** in parallel, +1 RTT sequential. Compute cost is negligible (one bigint recompute per
  plan).
- The healthy scan path adds nothing: both checks sit after `signerHeadGate`, on the armed path only.

### Tests the follow-up must carry

- **Unit test for A:** a consistent fork 8 s ahead, one block ahead, inside the gate window, priced on the fork. Expect
  `SCAN_SIGNER_BLOCK_HASH_MISMATCH` and 0 bundles. The honest scan block forwards unchanged. The `signerHead + 1` race
  is refused, never admitted.
- **Unit test for B:** an ETH/USD mismatch beyond the tolerance is refused. Within the tolerance the plan forwards, and
  net uses the signer's price.
- **Armed end-to-end:** the money-loser repro (1B) with the fork inside every clock tolerance, rather than relying on a
  `Date` bug. 0 bundles.
- **Rejection, idempotency and reduction tests** per AGENTS.md Lane B. HALT / FLATTEN stay unblocked: the checks apply
  to plans that open risk only.

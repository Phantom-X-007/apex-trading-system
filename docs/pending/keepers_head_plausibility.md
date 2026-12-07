# keepers_evm head trust: provisional evidence and block-number plausibility (W68, lane-b)

Follow-up to PR #731 (head `e45980b2`). Scope: `keepers_evm/evm_rpc.mjs` (`makeFailoverEvmRpc`, `openScan`,
per-chain head evidence). Ships disarmed; nothing here arms, signs or sends.

## Problem

`openScan` combines four clocks and refuses a head if any one of them refuses it. The clocks are the wall clock, the
endpoint's HTTP `Date`, the monotonic anchor and the attested floor (highest block number). Evidence (floor + anchor) is
raised only by attested heads. One exception exists. A head that ONLY the wall clock refuses as
`FUTURE_BLOCK_TIMESTAMP` still gets one attestation-only batch, because this PC's clock may be slow, and it then
becomes evidence.

At a cold start that one head is the only evidence. If it is a fork, it poisons the evidence:

- **Floor poisoning:** a jump-numbered fork (for example block 22,000,000 against an honest 21M chain, or +1,000,000
  numbers) makes every honest head `HEAD_REGRESSED` for the life of the process.
- **Anchor poisoning:** a timestamp-ahead fork makes honest heads `STALE_HEAD` until the anchor decays at 1 ms/s
  (hours).

Both are anchor-only refusals, so the keeper goes `HEAD_ANCHOR_BLOCKED`, its heartbeat freezes and the deadman restarts
it. The result is downtime without any safety gain: after the restart the evidence is forgotten anyway.

## Design

### Number/timestamp plausibility (pure, no I/O)

`headsOnOneChain(a, b, minBlockTimeS)` checks whether two heads can both be blocks of one honest chain:

- numbers do not advance faster than the timestamps allow: `dn * minBlockTimeS <= dts + minBlockTimeS + 2 s`;
- timestamps never go backwards with the number;
- at equal numbers, the timestamps agree within 2 s (a reorg sibling keeps its slot's time).

`minBlockTimeS` comes from `CHAIN_MIN_BLOCK_TIME_S`: Ethereum and its testnets 12 s, Base / OP and their testnets
2 s. The `minBlockTimeS` client option overrides it, for example 0.25 s for a 250 ms chain.

On an unknown chain the check is off, and so is everything below. Those chains behave exactly as before.

The check uses the chain's own timestamps, not the monotonic clock. The monotonic clock stops during system suspend /
VM pause, so "number advanced by about elapsed/blockTime" would refuse honest heads after a resume. It also cannot tell
a time-shifted fork whose numbers are consistent from a lagging endpoint: both lag the projection identically.

### Provisional evidence

A head attested through the slow-clock path (`attestHead`: refused by the wall clock alone) is **provisional**. It is
kept in `ev.prov.heads`, at most `PROVISIONAL_HEADS_KEPT` = 4 of them (the highest number and the highest anchors).
Each one is `{ number, timestamp, offsetS, monoS, floor, anchor }`. They sit beside the confirmed `ev.base`.

The merged fields (`maxNumber`, `anchorOffsetS`, `anchorMonoS`) stay the combination of both layers, so every existing
check refuses exactly what it refused before. This includes the wall-skew rules and anchor-reset semantics.

A provisional head leaves that state in one of two ways:

- **Promotion.** A confirmed head (admitted and attested) folds the provisional head into `base` when all of these
  hold:
  - it is on the same chain (`headsOnOneChain`);
  - it has reached the provisional head's number;
  - its supporting `Date`, if any, does not put the provisional head's time ahead.

  In the slow-PC-clock world this always happens, so behaviour there is unchanged.
- **Dispute.** The open of the chosen head Q decides it, Q's own verdicts leave the disputed part out, and the part is
  dropped once Q is attested. A wall-refused head is never supported, so it never drops anything.
  - **P not on Q's chain, and host support.** Host support: a distinct provider (eTLD+1) serves a head on Q's chain
    within `FUTURE_SKEW_S` of Q, with the wall agreeing on both. P's floor is dropped: P is not on this chain, so its
    number says nothing about it.

    P's anchor is dropped as well only with Date support too. Date support: Q's own current `Date` with the wall
    agreeing, or another verified head's current `Date` (wall agreeing) on Q's chain next to Q that dates Q current.
    A `Date` alone never drops a P from another chain, because a `Date` tells the time, not the chain: a low-numbered
    fork serves a current `Date`.
  - **P on Q's chain, and Date support.** P is dropped when P's ANCHOR alone calls Q stale, or when P's time runs more
    than `FUTURE_SKEW_S` ahead of that `Date`. P's floor alone never yields to a `Date`: a `Date` bounds a head's age,
    not whether a newer block exists, so an endpoint a few blocks behind is still refused. Two hosts alone never drop
    such a P, because two hosts can lag alike.
  - **Re-anchoring.** A full drop re-anchors the base at the supporting `Date` (`Date - mono`: a head of age 0 at that
    `Date`). So after a drop the anchor is never relearned only from a head that may be old, such as one from a missed
    slot while this PC's clock is slow. Without that rule the grid showed 33 s-old missed-slot heads admitted.
  - **Wall skew.** If the dropped head had set the wall skew, the skew is cleared and Q records its own.

### Witness Date (cold-start fork with a fast PC clock)

A head more than `FUTURE_SKEW_S` ahead of a DISTINCT provider's own current `Date` is treated as future. That provider's
head must be dated current by that `Date`, and this PC's wall clock must agree. Such a head is demoted when the head is
chosen, and `openScan` refuses it as `FUTURE_HEAD_HTTP_DATE` (never evidence).

This closes the "PC clock about +8 s ahead, 22M" residual. With the wall clock 8 s fast, a +20 s fork numbered
+1,000,000 read +12 s by the wall (inside `FUTURE_SKEW_S`). It was admitted at cold start next to an honest host, and its
floor then wedged every honest head `HEAD_REGRESSED`.

### Extra request

When provisional evidence would refuse the active head of a warm one-endpoint scan, the other endpoints are asked in the
same open. This is the one extra request the r8 future check already uses. It costs nothing while no provisional head
is pending, and nothing on healthy cycles.

## State transitions (per chain, process memory)

| from | event | to |
| --- | --- | --- |
| empty / base | admitted head attested | base raised (floor max, anchor sliding max or reset) |
| any | wall-only-future head attested (chain with a bound) | appended to prov.heads (pruned to 4) |
| prov | confirmed head on its chain, at or past its number, not contradicted by a `Date`, attested | folded into base |
| prov | Q attested whose open disputed P fully | P dropped; base re-anchored at the `Date`; skew cleared if P set it |
| prov | Q attested whose open disputed P's floor only | P keeps refusing as an anchor only |
| prov | confirmed head with anchor reset attested | every provisional anchor voided (reset = history not trusted) |
| any | process restart | empty (unchanged) |

## Invariants

1. Merged evidence equals base combined with prov (floor = max of counting floors; anchor = larger
   `offset + drift * mono`).
2. Without a dispute, every evidence verdict equals the verdict at `e45980b2`. The one new refusal is the witness
   `Date` (it only refuses).
3. Evidence changes only on an attested head. A dispute admits Q only for Q's own scan, and drops P only when Q is
   attested.
4. A provisional head is dropped only on evidence independent of both P and this PC's wall clock: a distinct provider
   on Q's chain (P not on it: floor only, or all of P with a `Date` as well), or a current `Date` (P on Q's chain:
   anchor / future time only, never its floor).
5. No new request on a healthy cycle.
6. HALT / FLATTEN are untouched: this module only reads.
7. Unknown chains (no bound) keep the evidence exactly as before. The witness `Date` applies to every chain.

## Failure modes considered

- **Crash / restart:** evidence is forgotten as before; provisional state is process memory too.
- **Disconnect / failed witness:** with no second endpoint answering there is no host support, so a head refused today
  stays refused.
- **Stale / lagging / stuck endpoint after a cold start with a slow PC clock:** P is honest and Q is on P's chain, so
  P's floor never yields and its anchor yields only to a `Date` that dates Q current. An honest server's `Date` calls a
  stale Q stale. Grid events: `stuck`, `stuckMid`, `lagging`, `allLag`.
- **Two hosts lagging alike:** they are on P's chain, so host support never disputes P (`allLag`).
- **Low-numbered fork with a current `Date` (an anvil fork carrying the real chain id) right after an honest
  provisional head:** a `Date` alone never drops a P from another chain. A host on the fork's chain would be needed,
  which means a second provider serving the same fork. Grid events: `lowFork` mid-run and from cycle 1, with and without
  a 20 s lag.
- **Missed slots while this PC is slow:** a full drop re-anchors at the `Date`, so 31–48 s-old heads stay refused.
- **Fast chains (250 ms, whole-second timestamps):** the check allows one block time plus 2 s of slack.
- **Monotonic clock stopped (suspend / VM pause):** the plausibility check never reads the monotonic clock.

## Residuals (stated)

- **One endpoint without any `Date` header:** no independent support exists, so a cold-start fork still poisons until
  the deadman restart. Armed chains need two RPC hosts, and real HTTP servers send `Date`.
- **One endpoint with a `Date`, and a jump-numbered cold-start fork:** dropping it would need a `Date` to judge a chain,
  which the low-numbered-fork guard forbids, so it still waits for the deadman restart.
- **Two Date-less hosts, and a fork from another chain:** the floor is dropped (no `HEAD_REGRESSED` wedge), but the
  anchor still refuses until the anchor decays or the deadman restarts the keeper. Re-anchoring would need a clock this
  PC does not own.
- **No `Date` anywhere, and a fork whose numbers fit its timestamps:** indistinguishable from a slow PC clock plus a
  lagging endpoint.
- **A fork no more than `FUTURE_SKEW_S` ahead of every `Date`:** within the system's clock tolerance.
- **The known gap from #731:** a fork that leads the wall clock (and every `Date`) by at most `FUTURE_SKEW_S`, or leads
  the anchor by at most `maxHeadAgeS + FUTURE_SKEW_S`, can still be admitted.

## Verification

The deterministic grid is `keepers_evm/test/unit/head_plausibility_grid.mjs`. It covers:

- chains: Ethereum 12 s, Base 2 s, and a 250 ms chain;
- wall skew from −30 to +30 s, in 2 s steps;
- an honest gap of 1–4 slots;
- 5 topologies: 1 or 2 providers, `Date` on none, one or all of them;
- 16 events: none; cold-start fork (consistent, or +1,000,000); mid-run fork; stuck at cold start / mid-run; lagging;
  all lagging; low-numbered fork (mid-run, from cycle 1, lagging 20 s); far-future head.

That is 29,760 scenarios.

- **Safety failure:** a forked / bogus head, or a head more than `maxHeadAgeS` old, is admitted.
- **Liveness-only:** no safety failure, and an honest head that is ≤ `maxHeadAgeS` old and within 2 blocks of the
  chain's latest block is refused anchor-only (`HEAD_ANCHOR_BLOCKED`).

| grid (29,760) | `e45980b2` | this change |
| --- | --- | --- |
| liveness_only | 2,630 | 2,045 |
| safety_failures | 6,188 | 5,356 |
| any anchor-only refusal of a fresh honest head | 6,938 | 5,620 |
| liveness_only, two providers with a `Date` (2-hdate + 2-date) | 307 | 25 |
| liveness_only, 1-date / 2-nodate / 1-nodate | 858 / 469 / 996 | 570 / 454 / 996 |

New admitted cycles (bad or lagging, per scenario, against `e45980b2`): **0**. 832 scenarios have fewer, all from the
witness `Date`.

`w68_head_plausibility_grid.test.mjs` runs a 3,360-scenario subset: skews −30 / −16 / −8 / 0 / 8 / 16 / 30, gaps 1 and
3, every chain, topology and event. Results on that subset:

- liveness_only: 307 → 234
- safety_failures: 716 → 612

The test fails if any cycle is admitted that `e45980b2` refused. The reference sets are frozen in
`fixtures/head_grid_before_e45980b2.json`.

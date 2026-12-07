# keepers_evm head trust: provisional evidence and block-number plausibility (W68, lane-b)

Follow-up to PR #731 (head `e45980b2`). Revised after cross-vendor review r2 of `fdffe8d8` (see the section at the end).
Scope: `keepers_evm/evm_rpc.mjs` (`makeFailoverEvmRpc`, `openScan`,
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

## The rule (review r2)

An HTTP `Date` header is untrusted input from a possibly hostile endpoint, primary or backup. Compared with
`e45980b2`, a `Date` may only ever REFUSE more. It may help an honest head only together with the head's own endpoint
AND an independent provider. A liveness gain that cannot be kept under that rule is dropped: safety beats liveness.

Mechanically, nothing this change adds ever removes evidence, and nothing it adds ever changes which head is chosen.

## Design

### Number/timestamp plausibility (pure, no I/O)

`headsOnOneChain(a, b, minBlockTimeS)` checks whether two heads can both be blocks of one honest chain:

- numbers do not advance faster than the timestamps allow: `dn * minBlockTimeS <= dts + minBlockTimeS + 2 s`;
- a higher number never carries an earlier timestamp (`dts >= 0` for `dn > 0`, as EVM consensus requires of a child
  block);
- at equal numbers, the timestamps agree within 2 s (a reorg sibling keeps its slot's time).

`minBlockTimeS` comes from `CHAIN_MIN_BLOCK_TIME_S`: Ethereum and its testnets 12 s, Base / OP and their testnets
2 s. The `minBlockTimeS` client option sets the bound for an unlisted chain, for example 0.25 s for a 250 ms chain.

On a listed chain the option may only LOWER the bound:

- A larger bound would call two honest heads of one chain two chains. Review r2 found that a 12 s bound on Base let a
  10-block-regressed head through.
- `makeFailoverEvmRpc` refuses such a bound when its chain is known at construction. `open()` clamps it to the table's
  value otherwise.

On an unknown chain without the option the check is off, and so is every provisional rule below. Those chains keep
the evidence exactly as before.

The check uses the chain's own timestamps, not the monotonic clock. The monotonic clock stops during system suspend /
VM pause, so "number advanced by about elapsed/blockTime" would refuse honest heads after a resume.

### Provisional evidence (never removed)

A head attested through the attestation-only path is **provisional** on a chain with a bound. The path covers:

- a head refused by the wall clock alone (`FUTURE_BLOCK_TIMESTAMP`);
- a head every other check admits but the witness `Date` refuses (below).

Provisional heads are kept in `ev.prov.heads`, at most `PROVISIONAL_HEADS_KEPT` = 4. Pruning keeps the highest number,
the head that set the wall skew, and the highest anchors. They sit beside the confirmed `ev.base`.

The merged fields (`maxNumber`, `anchorOffsetS`, `anchorMonoS`) are always both layers combined. Every check reads
them, so the evidence refuses exactly what `e45980b2` refused. An anchor reset still voids provisional anchors exactly
as it overwrote the base at `e45980b2`. A provisional head leaves that state only by **promotion**: a confirmed head
on its chain (`headsOnOneChain`) at or past its number folds it into `base`, unless corroborated real time puts its
time ahead (`unconfirmed`).

**Per-scan exemption (replaces fdffe8d8's dispute).** The open of chosen head Q may leave a provisional head P out of
Q's OWN verdicts, for that scan only. P stays evidence, so the next scan judges its head against P again and has to
earn its own exemption. There are two grounds:

- **P not on Q's chain, and host support.** P cannot be a block of Q's chain (`headsOnOneChain`), and a distinct
  provider (eTLD+1) serves a head on Q's chain within `FUTURE_SKEW_S` of Q, with the wall agreeing on both.

  Exempt: P's FLOOR. No `Date` is involved.
- **Corroborated real time D.** Two conditions must hold:
  1. Q's OWN `Date` is sound: it dates Q current, the wall agrees, and it is not more than 2 s behind Q's own
     timestamp.
  2. At least one DISTINCT provider's `Date` is sound for its own head. That head is on Q's chain, does not trail Q
     beyond the reorg tolerance (`ceil(2 s / minBt)` blocks on sub-second chains), and is not regressed below the
     evidence floor. Its `Date` also dates Q current and agrees with Q's within `FUTURE_SKEW_S`.

  D is the LARGER of those `Date`s. A slow or forged-old `Date` never lowers it while the other one is honest. A
  forged-new one only makes heads look older.

  Exempt:
  - all of P, when P's time runs more than `FUTURE_SKEW_S` ahead of D. P is then ahead of real time, so it is never
    an honest block;
  - P's anchor only, when that anchor alone calls Q stale. Q is current by both `Date`s.

  P's floor never yields to a `Date` otherwise: a `Date` bounds a head's age, not whether a newer block exists.

A head admitted on an exemption never resets the anchor. `e45980b2` refused it on that evidence, so it must not erase
that evidence either.

Why per-scan and not a permanent drop? fdffe8d8 dropped a disputed P for good. Once P stopped masking them, later
scans fell through to `e45980b2`'s own weaker single-`Date` paths. The adversarial grid showed the result: a hostile
backup serving a stale copy with a slow `Date` was admitted after a fork's floor was dropped.

Gone with the drop:

- re-anchoring at a `Date` (2B);
- evidence drops by a refused scan (2C);
- the cross-endpoint `Date` that 2A rode on.

### Witness Date (cold-start fork with a fast PC clock)

A head v is refused (`FUTURE_HEAD_HTTP_DATE`) as more than `FUTURE_SKEW_S` ahead of a DISTINCT provider's own sound
`Date` only when ALL of these hold:

- v is ahead of this PC's wall clock;
- v's own sound `Date` does not date it within `FUTURE_SKEW_S` of the wall clock;
- no distinct provider serves a head on v's chain next to v;
- the witness's `Date` is sound for the witness's own head and within `FUTURE_SKEW_S` of the wall clock;
- the witness is not regressed below the evidence floor.

**It is a refusal only.** It never takes part in choosing the head: fdffe8d8 demoted every honest head by it, so a
backup's fork won the cold start (1A–1D). It never moves the evidence either. A head every other check admits is still
attested, as provisional evidence, so a hostile witness that refuses honest heads cannot freeze the floor and anchor
and let a later fork through.

This closes the "PC clock about +8 s ahead, 22M" residual (R1). With the wall clock 8 s fast, a +20 s fork numbered
+1,000,000 read +12 s by the wall (inside `FUTURE_SKEW_S`). It was admitted at cold start next to an honest host, and
its floor then wedged every honest head `HEAD_REGRESSED`.

It applies on every chain, including unknown ones: it only refuses, and it reads clocks, not the chain table.

### Extra request

When provisional evidence would refuse the active head of a warm one-endpoint scan, the other endpoints are asked in
the same open, so that open can see whether its head is exempt. This is the one extra request the r8 future check
already uses. It costs nothing while no provisional head is pending or none refuses, and nothing on healthy cycles.

After a jump-numbered cold-start fork that is never promoted, it is paid on every refused-by-P cycle until the next
restart. That is the price of never dropping evidence.

## State transitions (per chain, process memory)

| from | event | to |
| --- | --- | --- |
| empty / base | admitted head attested | base raised (floor max, anchor sliding max or reset) |
| any | wall-only-future or witness-only-refused head attested (chain with a bound) | appended to prov.heads (pruned to 4) |
| prov | confirmed head on its chain, at or past its number, not ahead of corroborated real time, attested | folded into base |
| prov | Q admitted on an exemption from P | unchanged (P stays; Q raises base; no anchor reset) |
| prov | confirmed head with anchor reset attested (no exemption) | every provisional anchor voided (as e45980b2's base overwrite) |
| any | process restart | empty (unchanged) |

## Invariants

1. Merged evidence equals base combined with prov (floor = max of counting floors; anchor = larger
   `offset + drift * mono`).
2. Evidence is never lowered by anything this change adds. The only lowering is an anchor reset, under `e45980b2`'s
   rule, and never on an exemption.
3. Which head is chosen is decided exactly as at `e45980b2`, except that more endpoints may be asked (extra request).
   The witness `Date` only refuses.
4. An exemption needs evidence independent of P and of this PC's wall clock: a distinct provider on Q's chain (floor
   only), or two distinct providers' sound `Date`s, one of them Q's own. A lone `Date`, or a `Date` of another endpoint
   than Q's alone, never helps any head.
5. No new request on a healthy cycle.
6. HALT / FLATTEN are untouched: this module only reads.
7. Unknown chains (no bound) keep the evidence exactly as before. The witness `Date` refusal applies to every chain.

## Failure modes considered

- **Crash / restart:** evidence is forgotten as before; provisional state is process memory too.
- **Disconnect / failed witness:** with no second endpoint answering there is no host support and no corroborated
  time, so a head refused today stays refused.
- **Hostile secondary or backup `Date`.** Covered: slow, forged-old, forged-new, `ts - 15`, `= ts`, or equal to this
  PC's skewed wall clock, while serving an honest, regressed, low-forked or stale head. Results:
  - it never changes which head is chosen;
  - it never lowers the evidence;
  - it corroborates only together with Q's own sound `Date`, and only as the larger of the two;
  - adversarial grid: 0 cycles admitted that `e45980b2` refused.
- **Stale / lagging / stuck endpoint after a cold start with a slow PC clock:** P is honest and Q is on P's chain, so
  P's floor never yields. Its anchor yields only when both `Date`s say Q is current.
- **Two hosts lagging alike:** they are on P's chain, so host support never exempts anything (`allLag`).
- **Low-numbered fork with a current `Date` right after an honest provisional head:** no ground exists. A host on the
  fork's chain would need a second provider serving the same fork, and two `Date`s on P's chain would date P current.
- **Missed slots while this PC is slow:** nothing is re-anchored. P keeps refusing heads it calls stale unless two
  `Date`s say otherwise.
- **Fast chains (250 ms, whole-second timestamps):** the check allows one block time plus 2 s of slack, and witnesses
  may trail by `ceil(2 / minBt)` blocks.
- **Monotonic clock stopped (suspend / VM pause):** the plausibility check never reads the monotonic clock.

## Residuals (stated)

- **One `Date`-sending endpoint, or a `Date` on only one of two hosts (R2 / R3 of fdffe8d8):** dropped gains, back to
  exactly `e45980b2`'s refusals (deadman restart). One `Date` cannot be told from a forged slow one: 2A and 2B
  admitted stale heads that way. With a `Date` on both hosts the same events refuse no honest head.
- **Two `Date`-less hosts and a fork from another chain:** the floor no longer wedges (host support exempts each
  scan), but the anchor still refuses until the deadman restarts the keeper.
- **No `Date` anywhere, and a fork whose numbers fit its timestamps:** indistinguishable from a slow PC clock plus a
  lagging endpoint.
- **The known gap from #731:** a fork that leads the wall clock and every `Date` by at most `FUTURE_SKEW_S`, or leads
  the anchor by at most `maxHeadAgeS + FUTURE_SKEW_S`, can still be admitted. Its scan-derived prices can then reach
  an armed plan: see `docs/pending/keepers_scan_price_trust.md` (separate follow-up).
- **Pre-existing at `e45980b2`, unchanged:** a single endpoint's own current `Date` overrides an anchor-stale verdict
  and resets the anchor (#731 r6). A hostile endpoint serving a stale copy with a slow `Date` can use that while no
  floor refuses it. This change never makes that reachable where `e45980b2` refused, which the grids verify, but does
  not remove it.

## Verification

Two deterministic grids live in `keepers_evm/test/unit/head_plausibility_grid.mjs`. Every scenario is replayed
against `e45980b2`'s `evm_rpc.mjs`, against `fdffe8d8`, and against this change.

**Main grid** (29,760 scenarios):

- chains: Ethereum 12 s, Base 2 s, a 250 ms chain;
- wall skew from −30 to +30 s;
- an honest gap of 1–4 slots;
- 5 `Date` topologies;
- 16 events on endpoint A.

**Adversarial `Date` grid** (`ADV_GRID`, 23,040 scenarios):

- a hostile SECONDARY H, or an extra BACKUP M (a third provider), placed in 5 ways;
- 4 kinds of head it serves: honest, regressed 4 blocks, low-numbered fork, stale copy;
- 6 `Date` behaviours: slow −20 s, forged-old −35 s, forged-new +14 s, `ts − 15`, `= ts`, this PC's wall clock;
- 8 events on A;
- 3 chains, skews −16 / −8 / 0 / +8, gaps 1 / 3.

Definitions:

- **Safety failure:** a forked / bogus head, or a head more than `maxHeadAgeS` old, is admitted.
- **Liveness-only:** no safety failure, and an honest head that is ≤ `maxHeadAgeS` old and within 2 blocks of the
  chain's latest block is refused anchor-only (`HEAD_ANCHOR_BLOCKED`).
- **newly_admitted_vs_e45980b2:** scenarios with any cycle admitting a bad or lagging head that `e45980b2` refused.

| grid | head | liveness_only | safety_failures | any anchor-only refusal | newly_admitted_vs_e45980b2 |
| --- | --- | --- | --- | --- | --- |
| main (29,760) | e45980b2 | 2,630 | 6,188 | 6,938 | — |
| main (29,760) | fdffe8d8 | 2,045 | 5,356 | 5,620 | 0 |
| main (29,760) | this change | 2,654 | 5,948 | 6,747 | **0** |
| adversarial `Date` (23,040) | e45980b2 | 1,632 | 4,256 | 2,832 | — |
| adversarial `Date` (23,040) | fdffe8d8 | 758 | 5,868 | 1,724 | **3,866** (247,510 bad + 143,564 lagging cycles) |
| adversarial `Date` (23,040) | this change | 1,560 | 4,060 | 2,568 | **0** |

Reading the table:

- liveness_only rises on the main grid because about 240 scenarios that ADMITTED a fork at `e45980b2` now refuse it,
  so they are no longer safety failures. Some of those then count as liveness-only. Fresh honest chains refused
  anchor-only (any) fall.
- The main grid alone could not see the `Date` attacks: fdffe8d8 had 0 new admissions there.

CI subsets, frozen against `e45980b2` in `fixtures/`:

- **`w68_head_plausibility_grid.test.mjs`, main subset** (3,360 scenarios: skews −30 / −16 / −8 / 0 / 8 / 16 / 30,
  gaps 1 and 3):
  - liveness_only 307 → 304
  - safety_failures 716 → 692
  - any anchor-only refusal 802 → 778
- **Adversarial subset** (1,920 scenarios: Ethereum + Base, skews −16 / 0, gap 3, every placement, served head and
  `Date`, 4 events):
  - liveness_only 448 → 403
  - safety_failures 288 → 288
  - any anchor-only refusal 448 → 403

Both tests fail if any cycle is admitted that `e45980b2` refused.

`w68_head_date_adversary.test.mjs` ports the reviewer's repros: 1A, 1B (armed keeper cycle: 0 bundles), 1C, 1D, 2A,
2B, 2C and the `minBlockTimeS` override probe. Each fails at fdffe8d8. Every repro but the override probe also holds
at `e45980b2`, which has no override option.

## Review r2 of fdffe8d8 (Gemini, REQUEST_CHANGES): disposition

| finding | disposition |
| --- | --- |
| P0 `witnessDateFuture`: a backup's slow `Date` demotes honest heads (1A–1D) | refusal only, never selection; sound, near-wall, non-regressed witness; never against a head that is not ahead of the wall, its own near-wall `Date` or a host next to it; evidence follows the other verdicts |
| P1 2A: a regressed witness's `Date` drops an honest anchor | a `Date` corroborates only with Q's own sound `Date`, from a distinct provider on Q's chain, not trailing Q nor regressed; nothing is ever dropped |
| P1 2B: `Date = ts - 15` re-anchors 28 s behind real time | a `Date` behind its own head's timestamp by more than 2 s is not sound; no re-anchoring at all |
| P1 2C: a refused scan applies disputes | no disputes: an exemption touches only its own scan's verdicts, never the evidence |
| P2 grid: `Date = floor(utc)` everywhere, faults only on idx 0 | adversarial `Date` grid on secondary and backup endpoints, frozen in CI |
| nit: "never backwards" vs −2 s | `dts >= 0` for `dn > 0` |
| nit: prune nulls `skewFrom` | the skew-setting head is pinned in pruning |
| nit: too-large `minBlockTimeS` | refused above the table's bound (clamped when the chain is bound late) |

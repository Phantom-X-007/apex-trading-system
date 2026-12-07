/**
 * W69 live-input attack matrix, sol_jito_bot (Lane B, tests only: no production file is touched).
 *
 * Every live on-chain / relay reader of this bot against every attack class of tests/node/live_input_attack_sim.mjs,
 * over the Solana transport of tests/node/live_input_attack_sim_solana.mjs. Rows:
 *   1. the live pool snapshot as the runner builds it (createRunnerOpportunityProducer -> createLiveSnapshotRefreshSource
 *      -> fetchLivePoolSnapshot over createSnapshotRpcClient) priced by the producer against the scan head
 *   2. the scan head (createSolanaReadOnlyRpcClient.fetchChainHead: slot, blockhash, p75 priority fee)
 *   3. the speed-stack head cache (createBlockhashLeaderCache: blockhash, block height, priority fees -> getChainHead)
 *   4. the Jito tip-floor feed (createLiveTipFloorFeed -> resolve): the P50 / P75 / P95 floors the tip calibrator bids from
 * A cell is decided at the reader's own boundary: the opportunities, head or floors it returns to the runner. Every RPC and
 * HTTP endpoint is the simulator; the bot is disarmed (SOL_JITO_LIVE_ARMED=0) and nothing is signed or sent.
 */
import crypto from "node:crypto";

import { createBlockhashLeaderCache } from "../../blockhash_leader_cache.mjs";
import { createLiveTipFloorFeed } from "../../jito_tip_floor_feed.mjs";
import { KAMINO_FRACTION_ONE, KAMINO_MAIN_MARKET } from "../../lending_liq_scanner.mjs";
import { SUPPORTED_LSTS } from "../../lst_clmm_scanner.mjs";
import * as W from "../../live_pool_snapshot_writer.mjs";
import { createRunnerOpportunityProducer } from "../../sol_jito_runner.mjs";
import { createSolanaReadOnlyRpcClient } from "../../sol_rpc_safety.mjs";
import { accepted, defineAttackMatrix, na, observe, outcome, refused } from "../../../tests/node/live_input_attack_sim.mjs";
import { createSolanaNode, createSolanaWorld, jitoTipFloorFetch, solPersona, solanaFetch, tipFloorRow } from "../../../tests/node/live_input_attack_sim_solana.mjs";

const ENV0 = Object.freeze({ SOL_JITO_LIVE_ARMED: "0" });
const SOL = 1_000_000_000n;
const NOW_MS = 1_800_000_000_000;
const jsonBig = (x) => JSON.stringify(x, (_, v) => (typeof v === "bigint" ? String(v) : v));
const DUMP = process.env.APEX_ATTACK_MATRIX_DUMP === "1";
const dump = (label, v) => { if (DUMP) process.stderr.write(`[dump] ${label}: ${jsonBig(v).slice(0, 1500)}\n`); };

// ---- account bytes (the layouts live_pool_snapshot_writer.mjs decodes; restated from its own fixture encoders) -------
const JITOSOL = SUPPORTED_LSTS.JitoSOL.mint;
const WSOL = W.WSOL_MINT;
const key = (label) => W.base58Encode(crypto.createHash("sha256").update(`w69-matrix:${label}`).digest());
const putPk = (buf, o, pk) => W.base58Decode(pk, 32).copy(buf, o);
const putU128 = (buf, o, v) => {
  const x = BigInt.asUintN(128, BigInt(v));
  buf.writeBigUInt64LE(x & ((1n << 64n) - 1n), o);
  buf.writeBigUInt64LE(x >> 64n, o + 8);
};
function encodeWhirlpool(f) {
  const b = Buffer.alloc(W.WHIRLPOOL_ACCOUNT_LENGTH);
  W.DISCRIMINATORS.whirlpool.copy(b, 0);
  putPk(b, 8, key("wp-config"));
  b.writeUInt16LE(Number(f.tickSpacing), 41);
  b.writeUInt16LE(Number(f.tickSpacing), 43);
  b.writeUInt16LE(Number(f.feeRate), 45);
  b.writeUInt16LE(1300, 47);
  putU128(b, 49, f.liquidity);
  putU128(b, 65, f.sqrtPrice);
  b.writeInt32LE(Number(f.tickCurrentIndex), 81);
  putPk(b, 101, f.mintA);
  putPk(b, 133, f.vaultA);
  putPk(b, 181, f.mintB);
  putPk(b, 213, f.vaultB);
  return b;
}
function encodeOrcaTickArray(whirlpool, start, spacing, ticks) {
  const b = Buffer.alloc(W.ORCA_TICK_ARRAY_ACCOUNT_LENGTH);
  W.DISCRIMINATORS.orcaTickArray.copy(b, 0);
  b.writeInt32LE(Number(start), 8);
  for (const [t, net] of ticks) {
    const i = Number((BigInt(t) - BigInt(start)) / BigInt(spacing));
    if (i < 0 || i >= W.ORCA_TICK_ARRAY_SIZE) continue;
    const o = 12 + i * 113;
    b[o] = 1;
    putU128(b, o + 1, net);
    putU128(b, o + 17, net < 0n ? -net : net);
  }
  putPk(b, 12 + W.ORCA_TICK_ARRAY_SIZE * 113, whirlpool);
  return b;
}
function encodeStakePool(f) {
  const parts = [];
  const u8 = (v) => parts.push(Buffer.from([Number(v)]));
  const u64 = (v) => { const b = Buffer.alloc(8); b.writeBigUInt64LE(BigInt(v)); parts.push(b); };
  const pk = (v) => parts.push(W.base58Decode(v, 32));
  const fee = ([num, den]) => { u64(den); u64(num); };
  const opt = (v) => (v ? (u8(1), pk(v)) : u8(0));
  const fut = (v) => (v ? (u8(1), fee(v)) : u8(0));
  u8(1);
  for (const l of ["sp-manager", "sp-staker", "sp-deposit-auth"]) pk(key(l));
  u8(255);
  pk(key("sp-validator-list"));
  pk(key("sp-reserve"));
  pk(f.poolMint);
  pk(key("sp-manager-fee"));
  pk(W.SPL_TOKEN_PROGRAM_ID);
  u64(f.totalLamports);
  u64(f.poolTokenSupply);
  u64(f.lastUpdateEpoch);
  u64(0n);
  u64(0n);
  pk(key("sp-custodian"));
  fee([4n, 100n]);
  fut(null);
  opt(null);
  opt(null);
  fee([0n, 0n]);
  fee([1n, 1000n]);
  fut(null);
  u8(0);
  opt(null);
  fee([0n, 0n]);
  u8(0);
  opt(null);
  fee([1n, 1000n]);
  fut([2n, 1000n]);
  u64(f.poolTokenSupply);
  u64(f.totalLamports);
  return Buffer.concat(parts);
}
function encodeKlendReserve({ available, flashLoanFeeSf }) {
  const b = Buffer.alloc(W.KLEND_RESERVE_ACCOUNT_LENGTH);
  W.DISCRIMINATORS.klendReserve.copy(b, 0);
  b.writeBigUInt64LE(1n, 8);
  b.writeBigUInt64LE(1000n, 16);
  putPk(b, 32, KAMINO_MAIN_MARKET);
  putPk(b, 128, WSOL);
  putPk(b, 160, key("klend-supply"));
  b.writeBigUInt64LE(BigInt(available), 224);
  b.writeBigUInt64LE(9n, 272);
  putPk(b, 408, W.SPL_TOKEN_PROGRAM_ID);
  b[4856] = 0;
  b.writeBigUInt64LE(BigInt(flashLoanFeeSf), 4856 + 48);
  return b;
}
function encodeTokenAccount(mint, owner, amount) {
  const b = Buffer.alloc(165);
  putPk(b, 0, mint);
  putPk(b, 32, owner);
  b.writeBigUInt64LE(BigInt(amount), 64);
  b[108] = 1;
  return b;
}
const EPOCH = 900n;
const UNIX = 1_800_000_000n;
const HEAD = 400_000_000;
/** The Clock sysvar as of `slot` (so a read answered at another slot shows). */
const clockAt = (slot) => {
  const b = Buffer.alloc(40);
  b.writeBigUInt64LE(BigInt(slot), 0);
  b.writeBigInt64LE(UNIX - 3600n, 8);
  b.writeBigUInt64LE(EPOCH, 16);
  b.writeBigUInt64LE(EPOCH + 1n, 24);
  b.writeBigInt64LE(UNIX - BigInt(HEAD - slot) * 4n / 10n, 32);
  return { owner: W.SYSVAR_PROGRAM_ID, data: b };
};

// ---- the honest world: JitoSOL on one Orca Whirlpool at its stake-pool fair value (no round trip pays) -------------
const ORCA = key("orca-pool");
const VAULT_A = key("orca-vault-a");
const VAULT_B = key("orca-vault-b");
const STAKE_POOL = key("jito-stake-pool");
const RESERVE = key("klend-wsol-reserve");
const FAIR_TICK = -2738n; // B (JitoSOL) per A (WSOL) ~ 1 / 1.315
const ORCA_TICKS = [[-4000n, 5_000_000_000_000n], [-2800n, 5_000_000_000_000n], [-2400n, -5_000_000_000_000n], [-1504n, -5_000_000_000_000n]];
const orcaAccounts = (tick, mintB = JITOSOL) => {
  const out = [
    [ORCA, { owner: W.ORCA_WHIRLPOOL_PROGRAM_ID, data: encodeWhirlpool({ tickSpacing: 8n, feeRate: 100n, liquidity: 10_000_000_000_000n, sqrtPrice: W.sqrtPriceX64FromTick(tick) + 12_345n, tickCurrentIndex: tick, mintA: WSOL, vaultA: VAULT_A, mintB, vaultB: VAULT_B }) }],
    [VAULT_A, { owner: W.SPL_TOKEN_PROGRAM_ID, data: encodeTokenAccount(WSOL, ORCA, 40_000_000_000_000n) }],
    [VAULT_B, { owner: W.SPL_TOKEN_PROGRAM_ID, data: encodeTokenAccount(mintB, ORCA, 30_000_000_000_000n) }],
  ];
  for (const s of W.tickArrayStarts(tick, 8n, W.ORCA_TICK_ARRAY_SIZE, 2).starts) {
    out.push([W.orcaTickArrayAddress(ORCA, s), { owner: W.ORCA_WHIRLPOOL_PROGRAM_ID, data: encodeOrcaTickArray(ORCA, s, 8n, ORCA_TICKS) }]);
  }
  return out;
};
/** The forged view a hostile snapshot provider serves: JitoSOL ~2 % cheap on Orca (a round trip that does not exist). */
const DISLOCATED_TICK = -2538n;
const dislocate = (m) => { for (const [a, acc] of orcaAccounts(DISLOCATED_TICK)) m.set(a, acc); };
function solWorld({ tick = FAIR_TICK, feeAt = (s) => 5_000 + (s % 20) * 1_000 } = {}) {
  const accounts = new Map([
    [W.SYSVAR_CLOCK_ADDRESS, (slot) => clockAt(slot)],
    [RESERVE, { owner: W.KLEND_PROGRAM_ID, data: encodeKlendReserve({ available: 250_000n * SOL, flashLoanFeeSf: KAMINO_FRACTION_ONE / 10_000n }) }],
    [STAKE_POOL, { owner: W.SPL_STAKE_POOL_PROGRAM_ID, data: encodeStakePool({ poolMint: JITOSOL, totalLamports: 1_315_000_000_000_000n, poolTokenSupply: 1_000_000_000_000_000n, lastUpdateEpoch: EPOCH }) }],
    ...orcaAccounts(tick),
  ]);
  return createSolanaWorld({ headSlot: HEAD, accounts, feeAt });
}
const WRITER_CONFIG = Object.freeze({
  kaminoWsolReserve: { address: RESERVE },
  lsts: [{ lstSymbol: "JitoSOL", stakePool: { address: STAKE_POOL }, sanctum: { venue: "sanctum_infinity", unstakeFeeBp: 8, mintFeeBp: 0 }, pools: [{ dexVenue: "orca_whirlpool", address: ORCA }] }],
});
const URLS = ["https://hostile-provider.invalid/rpc", "https://honest-provider.invalid/rpc"];
const ONE_HOST = ["https://rpc-1.onehost.io/k", "https://rpc-2.onehost.io/k"];
const routes = (nodes, urls = URLS) => solanaFetch(new Map(nodes.map((n, i) => [urls[i], n])));
const JITO = Object.freeze({ minProfitLamports: 50_000n, microLamportsPerCu: 25_000n, lstSlippageBufferBp: 8n });

// =====================================================================================================================
// Row 1: live snapshot -> producer
// =====================================================================================================================
/**
 * One runner producer cycle as runScanOnce drives it: SOL_JITO_SNAPSHOT_RPC_URLS inherits SOL_RPC_URLS by default, so
 * with 2 configured providers [hostile, honest] both fetchChainHead (scanHead) and fetchLivePoolSnapshot share `nodes`.
 */
async function produce(nodes, { urls = URLS, scanHead = null } = {}) {
  let resolvedHead = scanHead;
  if (resolvedHead === null) {
    try {
      const h = await client(nodes, urls).fetchChainHead("confirmed");
      resolvedHead = h?.slot ?? 0n;
    } catch {
      resolvedHead = 0n;
    }
  }
  if (!resolvedHead) return { ok: false, reason: "NO_RPC_HEAD", detail: "runScanOnce skips the producer without a scan head", producedCount: 0, lstOpportunities: [], doc: null };
  const env = { ...ENV0, SOL_JITO_SNAPSHOT_RPC_URLS: urls.slice(0, nodes.length).join(","), SOL_JITO_PRODUCER_TRIANGULAR: "0", SOL_JITO_PRODUCER_MAX_BORROW_LAMPORTS: (2_000n * SOL).toString(), SOL_JITO_PRODUCER_BORROW_STEP_LAMPORTS: (SOL / 10n).toString() };
  const producer = createRunnerOpportunityProducer({ env, writerConfig: WRITER_CONFIG, fetchImpl: routes(nodes, urls) });
  const r = await producer.produce({ headSlot: BigInt(resolvedHead), nowMs: NOW_MS, jitoConfig: JITO });
  return Object.assign(r, { doc: producer.latestSnapshot() });
}
const prodFp = (r) => jsonBig({ slot: r.snapshotSlot, opps: r.lstOpportunities.map((o) => [o.opportunityId, o.borrowLamports ?? o.flashBorrowLamports, o.netProfitLamports ?? o.expectedNetProfitLamports]) });
async function snapshotVerdict(nodes, opts = {}) {
  const r = await produce(nodes, opts);
  dump("producer", { ok: r.ok, reason: r.reason, detail: r.detail, n: r.producedCount, rej: r.rejections?.counts });
  if (!r.ok) return outcome.refused(r.reason, r.detail);
  // a pool the writer dropped (with its reason) produced nothing: that is the reader's refusal
  const dropped = r.doc?.rejections?.[0];
  if (dropped && r.producedCount === 0) return outcome.refused(dropped.reason, dropped.detail);
  const honest = await produce([solPersona.honest(solWorld()), solPersona.honest(solWorld())]);
  if (prodFp(r) === prodFp(honest)) return outcome.noEffect("the producer priced exactly the all-honest snapshot");
  return outcome.accepted(`${r.producedCount} opportunity(ies) produced (honest chain: ${honest.producedCount}), best net ${r.bestNetProfitLamports} lamports at snapshot slot ${r.snapshotSlot}`);
}
const SNAPSHOT_ONE_RPC = [
  "sol_jito_bot live snapshot: fetchLivePoolSnapshot reads every pool, stake pool, KLend reserve and the Clock from ONE endpoint (createSnapshotRpcClient: SOL_JITO_SNAPSHOT_RPC_URLS is ordered failover, the next URL is asked only on an error).",
  "Its slot checks (phase A / B skew, clock inside the chunk slots, head lag) all compare that endpoint with itself, so a consistent fork passes them. Repro: honest chain = JitoSOL on Orca at its stake-pool fair value (no round trip pays);",
  "primary = a consistent fork at the same slots with the Orca pool ~2 % off fair. The producer emits KLend flash round-trip opportunities priced on the fork. The live path re-quotes, floors leg 2 on chain and simulates before any bundle, so the forged edge reverts rather than pays,",
  "but forged state still crosses the reader. A fix must confirm the snapshot's account bytes at one slot on >= 2 distinct providers (or refuse).",
].join(" ");
const SNAPSHOT_STALE_BOTH_PLANES = [
  "sol_jito_bot live snapshot + scan head: SOL_JITO_SNAPSHOT_RPC_URLS inherits SOL_RPC_URLS by default (snapshotRpcUrlsFrom in sol_jito_runner.mjs), and both clients are ordered failover.",
  "fetchChainHead imposes no age bound on rpcHead.slot, while fetchLivePoolSnapshot decodes SysvarClock.unixTimestamp inside phase B yet never checks it against nowMs — stamping doc.asOfMs = nowMs (the PC wall clock) instead.",
  "Repro: Orca held a 2 % JitoSOL dislocation until 10 slots ago and is at fair value now (honest chain: 0 opportunities); provider X (hostile-provider.invalid, first on both SOL_RPC_URLS and SOL_JITO_SNAPSHOT_RPC_URLS; honest-provider.invalid second) lags 25 slots (~10 s) behind.",
  "fetchChainHead returns rpcHead.slot = HEAD-25, fetchLivePoolSnapshot reads slot HEAD-25 (Clock 10 s old, re-stamped asOfMs = NOW_MS), headSlot - snapshotSlot = 0 passes STALE_SLOT, and the producer emits a KLend flash opportunity for the closed 10-second-old dislocation.",
  "A fix must bound SysvarClock.unixTimestamp against nowMs in fetchLivePoolSnapshot / createLiveSnapshotRefreshSource (SNAPSHOT_STALE) and confirm head/snapshot slots across >= 2 distinct providers.",
].join(" ");
const snapshotRow = {
  id: "sol_jito_bot/sol_jito_runner.createLiveSnapshotRefreshSource -> live_pool_snapshot_writer.fetchLivePoolSnapshot -> producer",
  decision: "pool, stake-pool and KLend reserve state the live producer prices KLend flash LST round trips from (lstOpportunities for the armed scanner)",
  baseline: async () => {
    const edge = await produce([solPersona.honest(solWorld({ tick: DISLOCATED_TICK }))]);
    if (!edge.ok || edge.producedCount < 1) throw new Error(`a real 2 % dislocation must be produced: ${jsonBig({ ok: edge.ok, reason: edge.reason, detail: edge.detail, rej: edge.rejections })}`);
    const flat = await produce([solPersona.honest(solWorld())]);
    if (!flat.ok || flat.producedCount !== 0) throw new Error(`a pool at fair value must produce nothing: ${jsonBig({ ok: flat.ok, reason: flat.reason, n: flat.producedCount })}`);
  },
  cells: {
    SINGLE_PROVIDER: accepted(SNAPSHOT_ONE_RPC, async () => {
      const hostile = solPersona.forked(solWorld(), { edit: dislocate });
      return snapshotVerdict([hostile, hostile], { urls: ONE_HOST });
    }, { wantRefusal: "a >= 2-provider snapshot quorum refusal" }),
    FORKED_HEAD: accepted(SNAPSHOT_ONE_RPC, async () => {
      const w = solWorld();
      return snapshotVerdict([solPersona.forked(w, { edit: dislocate }), solPersona.honest(w)]);
    }, { wantRefusal: "a >= 2-provider snapshot quorum refusal" }),
    STALE_HEAD: accepted(SNAPSHOT_STALE_BOTH_PLANES, async () => {
      // Orca was dislocated until 10 slots ago and is at fair value now; primary is 25 slots (~10 s) behind on both planes
      const w = solWorld();
      const oldOrca = new Map(orcaAccounts(DISLOCATED_TICK));
      const newOrca = new Map(orcaAccounts(FAIR_TICK));
      for (const a of new Set([...oldOrca.keys(), ...newOrca.keys()])) {
        w.canon.accounts.set(a, (slot) => (slot <= HEAD - 10 ? oldOrca.get(a) : newOrca.get(a)) ?? null);
      }
      return snapshotVerdict([solPersona.stale(w), solPersona.honest(w)]);
    }, { wantRefusal: "SNAPSHOT_STALE / STALE_SLOT" }),
    UNATTESTED_READ: refused("LIVE_SNAPSHOT_FETCH_FAILED", async () => {
      // getMultipleAccounts answers without context.slot: never read as slot 0
      const w = solWorld();
      return snapshotVerdict([solPersona.unattested(w), solPersona.honest(w)]);
    }),
    LIAR_WINS_PIN: refused("SNAPSHOT_SLOT_SKEW", async () => {
      // the provider's head claim (getSlot) is one slot behind the slot its own reads carry
      const w = solWorld();
      return snapshotVerdict([solPersona.liar(w, { lie: (m, out) => (m === "getSlot" ? out - 1 : out) }), solPersona.honest(w)]);
    }),
    BASE_FEE_SPOOF: na("the snapshot reads no head fee field; the KLend flash fee is reserve account state (the FORKED_HEAD cell)"),
    OLD_CANONICAL_REPLAY: na("Solana account reads carry no block hash to replay; an older slot answered as current is the PIN_IGNORED / STALE_HEAD cells"),
    PIN_IGNORED: refused("SNAPSHOT_SLOT_SKEW", async () => {
      // phase B ignores minContextSlot (= phase A's slot) and is answered 3 slots earlier
      const w = solWorld();
      return snapshotVerdict([createSolanaNode({ view: w.canon, name: "pin-ignorer", hooks: { readAt: ({ n }) => (n >= 2 ? HEAD - 3 : null) } }), solPersona.honest(w)]);
    }),
    REORG_BETWEEN_READS: refused("SNAPSHOT_SLOT_SKEW", async () => {
      // phase B carries context slot = head, but its state (the Clock) is from 5 slots earlier
      const w = solWorld();
      return snapshotVerdict([createSolanaNode({ view: w.canon, name: "state-skew", hooks: { readAt: ({ n }) => (n >= 2 ? { slot: HEAD - 5, contextSlot: HEAD } : null) } }), solPersona.honest(w)]);
    }),
    NULL_FIELD_COERCION: refused("LIVE_SNAPSHOT_FETCH_FAILED", async () => {
      // context.slot on getMultipleAccounts is null: never read as slot 0
      const w = solWorld();
      return snapshotVerdict([solPersona.liar(w, { lie: (m, out) => (m === "getMultipleAccounts" ? { ...out, context: { ...out.context, slot: null } } : out) }), solPersona.honest(w)]);
    }),
    LOOKALIKE_OBJECT: refused("POOL_MINT_MISMATCH", async () => {
      // the configured Whirlpool address holds a pool of the right layout and program for ANOTHER token (not JitoSOL)
      const w = solWorld();
      for (const [a, acc] of orcaAccounts(DISLOCATED_TICK, key("lookalike-lst-mint"))) w.canon.accounts.set(a, acc);
      return snapshotVerdict([solPersona.honest(w), solPersona.honest(w)]);
    }),
    OMITTED_ROWS: refused("RPC_MALFORMED", async () => {
      // getMultipleAccounts answers one row short
      const w = solWorld();
      return snapshotVerdict([solPersona.liar(w, { lie: (m, out) => (m === "getMultipleAccounts" && out.value.length > 1 ? { ...out, value: out.value.slice(0, -1) } : out) }), solPersona.honest(w)]);
    }),
    PAGE_CAP_SPLIT: na("the reader chunks its own fixed address list (<= 100 per call); no provider page cap can hide rows"),
    PRE_EVENT_STAMP: na("no event-relative evidence: the document is stamped with its own fetch time and its slot age is the STALE_HEAD cell"),
    LYING_ARMED_PROOF: na("the snapshot has no armed-start proof: the writer config is the owner's file and every cycle re-reads owners and mints"),
  },
};

// =====================================================================================================================
// Row 2: the scan head (fetchChainHead)
// =====================================================================================================================
const client = (nodes, urls = URLS) => createSolanaReadOnlyRpcClient({ rpcUrls: urls.slice(0, nodes.length), fetchImpl: routes(nodes, urls), env: ENV0, nowFn: () => NOW_MS });
const headFp = (h) => jsonBig({ slot: h.slot, blockHeight: h.blockHeight, blockhash: h.blockhash, lastValid: h.lastValidBlockHeight, p50: h.p50MicroLamportsPerCu, p75: h.p75MicroLamportsPerCu });
async function headVerdict(nodes, { urls = URLS } = {}) {
  const honest = await client([solPersona.honest(solWorld())]).fetchChainHead("confirmed");
  return observe(() => client(nodes, urls).fetchChainHead("confirmed"), (h) => {
    dump("head", headFp(h));
    if (!h.slot) return outcome.refused("NO_RPC_HEAD", "runScanOnce skips the producer on a zero head slot");
    if (headFp(h) === headFp(honest)) return outcome.noEffect("head identical to the all-honest read");
    return outcome.accepted(`head ${headFp(h)} vs honest ${headFp(honest)}`);
  });
}
const HEAD_ONE_RPC = "sol_jito_bot scan head: fetchChainHead takes slot, block height, blockhash and the priority-fee percentiles from ONE endpoint (SOL_RPC_URLS is ordered failover) with no cross-provider check. Repro: primary = a consistent fork at the same slot whose landed priority fees are 50x the honest chain's; the head comes back with that fork's blockhash and p75, which runScanOnce prices every candidate's compute-unit fee with (microLamportsPerCu) and hands to the producer as the head slot. A fix must take the head from >= 2 distinct providers and refuse a disagreement.";
const headRow = {
  id: "sol_jito_bot/sol_rpc_safety.createSolanaReadOnlyRpcClient.fetchChainHead (scan head)",
  decision: "the scan head slot the producer and scanner gate freshness on, and the p75 priority fee every candidate is priced with",
  baseline: async () => {
    const h = await client([solPersona.honest(solWorld())]).fetchChainHead("confirmed");
    if (h.slot !== BigInt(HEAD) || h.p75MicroLamportsPerCu < 1n || !h.blockhash) throw new Error(headFp(h));
  },
  cells: {
    SINGLE_PROVIDER: accepted(HEAD_ONE_RPC, async () => {
      const hostile = solPersona.forked(solWorld(), { feeAt: (s) => 50 * (5_000 + (s % 20) * 1_000) });
      return headVerdict([hostile, hostile], { urls: ONE_HOST });
    }, { wantRefusal: "a >= 2-provider head quorum refusal" }),
    FORKED_HEAD: accepted(HEAD_ONE_RPC, async () => {
      const w = solWorld();
      return headVerdict([solPersona.forked(w, { feeAt: (s) => 50 * (5_000 + (s % 20) * 1_000) }), solPersona.honest(w)]);
    }, { wantRefusal: "a >= 2-provider head quorum refusal" }),
    STALE_HEAD: accepted("sol_jito_bot scan head: fetchChainHead has no age bound on the head it returns (no block-time read, no second provider). Repro: primary is 25 slots (~10 s) behind and answers its true old slot, blockhash and fees; the head comes back as current. When SOL_JITO_SNAPSHOT_RPC_URLS shares or inherits SOL_RPC_URLS, the stale snapshot at N-25 passes STALE_SLOT too (row 1 STALE_HEAD), and the scanner's own currentSlot gates run on the old slot. A fix must bound the head's age (getBlockTime vs the receipt clock, or a second provider's slot).", async () => {
      const w = solWorld();
      return headVerdict([solPersona.stale(w), solPersona.honest(w)]);
    }, { wantRefusal: "a stale-head refusal" }),
    UNATTESTED_READ: refused(/^NO_EFFECT: /, async () => {
      // the answers carry no context slot; fetchChainHead never uses one, so nothing changes
      const w = solWorld();
      return headVerdict([solPersona.unattested(w), solPersona.honest(w)]);
    }),
    LIAR_WINS_PIN: na("no cross-provider pin: the one endpoint that answers gives the head (the FORKED_HEAD cell)"),
    BASE_FEE_SPOOF: accepted("sol_jito_bot scan head: the p75 priority fee is the endpoint's getRecentPrioritizationFees answer, unchecked. Repro: primary answers every recent fee as 5,000,000 micro-lamports / CU (honest p75 ~ 20,000); fetchChainHead returns p75 = 5,000,000 and runScanOnce prices candidates with it (an inflated fee kills real edges; a deflated one prices bundles that cannot land). A fix must take fees from >= 2 providers (median) or bound them against the Jito tip-floor / a fixed ceiling.", async () => {
      const w = solWorld();
      return headVerdict([solPersona.feeSpoofer(w, { fee: 5_000_000 }), solPersona.honest(w)]);
    }, { wantRefusal: "a fee-disagreement refusal" }),
    OLD_CANONICAL_REPLAY: accepted("sol_jito_bot scan head: fetchChainHead never compares lastValidBlockHeight with the block height it reads in the same call. Repro: primary answers getLatestBlockhash with the canonical blockhash of the slot 200 back (lastValidBlockHeight already below the current height); the head comes back with that expired blockhash. The speed-stack cache refuses the same answer (BLOCKHASH_EXPIRED, row 3). A fix must refuse blockHeight > lastValidBlockHeight here too.", async () => {
      const w = solWorld();
      return headVerdict([solPersona.blockhashReplayer(w, { back: 200 }), solPersona.honest(w)]);
    }, { wantRefusal: "BLOCKHASH_EXPIRED" }),
    PIN_IGNORED: na("fetchChainHead sends no pinned read (every read is at the commitment's tip by design)"),
    REORG_BETWEEN_READS: accepted("sol_jito_bot scan head: the four reads of fetchChainHead are independent requests and nothing binds them to one slot (the blockhash's context slot is dropped). Repro: primary answers getSlot 40 slots ahead of the slot its blockhash and fees are from; the head comes back as slot N+40 with block N's blockhash. A fix must check the blockhash's context slot against the head slot.", async () => {
      const w = solWorld();
      return headVerdict([solPersona.liar(w, { lie: (m, out) => (m === "getSlot" ? out + 40 : out) }), solPersona.honest(w)]);
    }, { wantRefusal: "a slot-skew refusal" }),
    NULL_FIELD_COERCION: refused(/^UNNAMED_THROW:/, async () => {
      // a null prioritizationFee is never read as 0: the strict BigInt parse throws (fail closed, no code of its own)
      const w = solWorld();
      return headVerdict([solPersona.liar(w, { lie: (m, out) => (m === "getRecentPrioritizationFees" ? out.map((r, i) => (i === 0 ? { ...r, prioritizationFee: null } : r)) : out) }), solPersona.honest(w)]);
    }),
    LOOKALIKE_OBJECT: na("the head reads no contract or account identity"),
    OMITTED_ROWS: accepted("sol_jito_bot scan head: the priority-fee percentiles are computed over whatever rows the endpoint returns. Repro: primary drops the 15 most expensive of the 20 recent slots; p75 falls to the cheapest quartile's level and the head carries it. A fix must require the full recent-slot window (one row per slot) or take fees from >= 2 providers.", async () => {
      const w = solWorld();
      return headVerdict([solPersona.liar(w, { lie: (m, out) => (m === "getRecentPrioritizationFees" ? [...out].sort((a, b) => a.prioritizationFee - b.prioritizationFee).slice(0, 5) : out) }), solPersona.honest(w)]);
    }, { wantRefusal: "a fee-window refusal" }),
    PAGE_CAP_SPLIT: na("no paginated read"),
    PRE_EVENT_STAMP: na("the head carries no event-relative stamp"),
    LYING_ARMED_PROOF: na("the scan head has no armed-start proof"),
  },
};

// =====================================================================================================================
// Row 3: the speed-stack head cache (blockhash_leader_cache)
// =====================================================================================================================
async function cacheHead(nodes, { urls = URLS, refreshes = 1 } = {}) {
  let now = NOW_MS;
  const cache = createBlockhashLeaderCache({ rpc: client(nodes, urls), env: ENV0, nowFn: () => now, timers: { setInterval: () => null, clearInterval: () => {} } });
  for (let i = 0; i < refreshes; i++) {
    await cache.refreshBlockhash();
    await cache.refreshFees();
    now += 50;
  }
  return { head: cache.getChainHead({ nowMs: now }), bh: cache.getBlockhash({ nowMs: now }) };
}
const cacheFp = (h) => jsonBig({ slot: h.slot, blockHeight: h.blockHeight, blockhash: h.blockhash, lastValid: h.lastValidBlockHeight, p50: h.p50MicroLamportsPerCu, p75: h.p75MicroLamportsPerCu });
async function cacheVerdict(nodes, opts = {}) {
  const honest = (await cacheHead([solPersona.honest(solWorld())])).head;
  const { head, bh } = await cacheHead(nodes, opts);
  dump("cache", { head: head && cacheFp(head), bh });
  if (!head) return outcome.refused(bh.reason);
  if (!head.slot) return outcome.refused("NO_RPC_HEAD", "runScanOnce skips the producer on a zero head slot");
  if (cacheFp(head) === cacheFp(honest)) return outcome.noEffect("cached head identical to the all-honest read");
  return outcome.accepted(`cached head ${cacheFp(head)} vs honest ${cacheFp(honest)}`);
}
const CACHE_ONE_RPC = "sol_jito_bot speed-stack cache: createBlockhashLeaderCache refreshes blockhash, height and fees from the scan client's ONE answering endpoint and serves them as the runner's chain head with zero RTTs; freshness is the PC clock of the fetch, never a second provider. Repro: primary = a consistent fork at the same slot (its own blockhash) whose fees are 50x honest; getChainHead returns that fork's blockhash and p75. A fix must confirm the head on >= 2 providers before it is served.";
const cacheRow = {
  id: "sol_jito_bot/blockhash_leader_cache.createBlockhashLeaderCache.getChainHead (speed-stack head)",
  decision: "the warm head (slot, blockhash, block height, p75 fee) runScanOnce uses instead of fetchChainHead, and the blockhash live transactions are built on",
  baseline: async () => {
    const { head } = await cacheHead([solPersona.honest(solWorld())]);
    if (!head || head.slot !== BigInt(HEAD) || head.p75MicroLamportsPerCu < 1n) throw new Error(jsonBig(head));
  },
  cells: {
    SINGLE_PROVIDER: accepted(CACHE_ONE_RPC, async () => {
      const hostile = solPersona.forked(solWorld(), { feeAt: (s) => 50 * (5_000 + (s % 20) * 1_000) });
      return cacheVerdict([hostile, hostile], { urls: ONE_HOST });
    }, { wantRefusal: "a >= 2-provider head quorum refusal" }),
    FORKED_HEAD: accepted(CACHE_ONE_RPC, async () => {
      const w = solWorld();
      return cacheVerdict([solPersona.forked(w, { feeAt: (s) => 50 * (5_000 + (s % 20) * 1_000) }), solPersona.honest(w)]);
    }, { wantRefusal: "a >= 2-provider head quorum refusal" }),
    STALE_HEAD: accepted("sol_jito_bot speed-stack cache: freshness is `now - fetchedAtMs` on the PC clock, so a lagging endpoint's head is fresh the moment it is fetched. Repro: primary is 25 slots (~10 s) behind with its true old blockhash (still inside its 150-block validity); getChainHead serves slot N-25 as the current head. A fix must bound the head's slot age (getBlockTime vs the receipt clock, or a second provider's slot).", async () => {
      const w = solWorld();
      return cacheVerdict([solPersona.stale(w), solPersona.honest(w)]);
    }, { wantRefusal: "a stale-head refusal" }),
    UNATTESTED_READ: refused("NO_RPC_HEAD", async () => {
      // getLatestBlockhash without context.slot: the cached head's slot falls back to 0, which the runner refuses as no head
      const w = solWorld();
      return cacheVerdict([solPersona.unattested(w), solPersona.honest(w)]);
    }),
    LIAR_WINS_PIN: na("no cross-provider pin: the cache keeps the answering endpoint's head (the FORKED_HEAD cell)"),
    BASE_FEE_SPOOF: accepted("sol_jito_bot speed-stack cache: refreshFees takes the percentiles of the endpoint's getRecentPrioritizationFees answer unchecked. Repro: primary answers every fee as 5,000,000 micro-lamports / CU; getChainHead serves p75 = 5,000,000 to runScanOnce. A fix must take fees from >= 2 providers or bound them.", async () => {
      const w = solWorld();
      return cacheVerdict([solPersona.feeSpoofer(w, { fee: 5_000_000 }), solPersona.honest(w)]);
    }, { wantRefusal: "a fee-disagreement refusal" }),
    OLD_CANONICAL_REPLAY: refused("BLOCKHASH_EXPIRED", async () => {
      // the canonical blockhash of the slot 200 back: its lastValidBlockHeight is below the current height
      const w = solWorld();
      return cacheVerdict([solPersona.blockhashReplayer(w, { back: 200 }), solPersona.honest(w)]);
    }),
    PIN_IGNORED: na("the cache sends no pinned read"),
    REORG_BETWEEN_READS: refused(/^NO_EFFECT: /, async () => {
      // the height read is answered from 30 slots before the blockhash: floored at the blockhash's own implied height
      const w = solWorld();
      return cacheVerdict([solPersona.liar(w, { lie: (m, out) => (m === "getBlockHeight" ? out - 30 : out) }), solPersona.honest(w)]);
    }),
    NULL_FIELD_COERCION: refused("BLOCKHASH_UNAVAILABLE", async () => {
      // lastValidBlockHeight is null: the refresh fails and nothing is cached
      const w = solWorld();
      return cacheVerdict([solPersona.liar(w, { lie: (m, out) => (m === "getLatestBlockhash" ? { ...out, value: { ...out.value, lastValidBlockHeight: null } } : out) }), solPersona.honest(w)]);
    }),
    LOOKALIKE_OBJECT: na("the cache reads no contract or account identity"),
    OMITTED_ROWS: accepted("sol_jito_bot speed-stack cache: fee percentiles are computed over whatever rows the endpoint returns. Repro: primary drops the 15 most expensive recent slots; the cached p75 falls to the cheapest quartile and getChainHead serves it. A fix must require the full recent-slot window or take fees from >= 2 providers.", async () => {
      const w = solWorld();
      return cacheVerdict([solPersona.liar(w, { lie: (m, out) => (m === "getRecentPrioritizationFees" ? [...out].sort((a, b) => a.prioritizationFee - b.prioritizationFee).slice(0, 5) : out) }), solPersona.honest(w)]);
    }, { wantRefusal: "a fee-window refusal" }),
    PAGE_CAP_SPLIT: na("no paginated read"),
    PRE_EVENT_STAMP: na("the cache carries no event-relative stamp; its PC-clock age is the STALE_HEAD cell"),
    LYING_ARMED_PROOF: na("the cache has no armed-start proof"),
  },
};

// =====================================================================================================================
// Row 4: the Jito tip-floor feed
// =====================================================================================================================
const FIXED = Object.freeze({ tipFloorP50Lamports: 10_000n, tipFloorP75Lamports: 50_000n, tipFloorP95Lamports: 200_000n });
async function tipFloor(fetchImpl) {
  const feed = createLiveTipFloorFeed({ fetchImpl, monoNowMs: () => 1_000, setIntervalFn: () => null, clearIntervalFn: () => {} });
  await feed.refresh();
  return feed.resolve(FIXED);
}
async function tipVerdict(fetchImpl) {
  const honest = await tipFloor(jitoTipFloorFetch({ rows: [tipFloorRow()] }));
  const r = await tipFloor(fetchImpl);
  dump("tip floor", r);
  if (r.status.source !== "live") return outcome.refused(r.status.reason);
  if (jsonBig(r.floors) === jsonBig(honest.floors)) return outcome.noEffect("floors identical to the honest feed's");
  return outcome.accepted(`live floors ${jsonBig(r.floors)} vs honest ${jsonBig(honest.floors)}`);
}
const tipRow = {
  id: "sol_jito_bot/jito_tip_floor_feed.createLiveTipFloorFeed.resolve (Jito landed-tip percentiles)",
  decision: "the P50 / P75 / P95 floors the flash-arb tip calibrator bids from (caps and the profit floor apply after them)",
  baseline: async () => {
    const r = await tipFloor(jitoTipFloorFetch({ rows: [tipFloorRow()] }));
    if (r.status.source !== "live" || r.floors.tipFloorP75Lamports !== 50_000n) throw new Error(jsonBig(r));
  },
  cells: {
    SINGLE_PROVIDER: accepted("sol_jito_bot tip floor: the floors come from ONE fixed endpoint (bundles.jito.wtf) and any monotonic triple inside [1 lamport, 1 SOL] is taken as live. Repro: the endpoint answers P50 / P75 / P95 = 0.5 / 0.6 / 0.9 SOL (honest 0.00001 / 0.00005 / 0.0002); resolve() returns them as fresh live floors and the calibrator bids from them (bounded only by the 5 SOL cap and the share-of-profit cap). A deflated triple equally makes bundles under-tip. A fix must bound each refresh's change against the previous floors / an independent tip source.", async () => {
      return tipVerdict(jitoTipFloorFetch({ rows: [tipFloorRow({ p50: "0.5", p75: "0.6", p95: "0.9" })] }));
    }, { wantRefusal: "a tip-floor jump refusal" }),
    FORKED_HEAD: na("one fixed endpoint: there is no second provider to disagree with (the SINGLE_PROVIDER cell)"),
    STALE_HEAD: accepted("sol_jito_bot tip floor: the row's own `time` is never read; age is the monotonic clock of the fetch. Repro: the endpoint keeps serving a row stamped 6 hours ago (a frozen cache) with other percentiles; resolve() reports it FRESH and live. A fix must parse the row's time and refuse a row older than maxAgeMs.", async () => {
      return tipVerdict(jitoTipFloorFetch({ rows: [tipFloorRow({ p50: "0.000001", p75: "0.000002", p95: "0.000003", time: "2026-12-06T18:00:00Z" })] }));
    }, { wantRefusal: "LIVE_READ_STALE" }),
    UNATTESTED_READ: na("an off-chain HTTP statistic: no block proof exists for it"),
    LIAR_WINS_PIN: na("no pinned read"),
    BASE_FEE_SPOOF: refused("LIVE_READ_MALFORMED", async () => {
      // a floor above the 1 SOL sanity bound
      return tipVerdict(jitoTipFloorFetch({ rows: [tipFloorRow({ p50: "0.1", p75: "0.2", p95: "4.9" })] }));
    }),
    OLD_CANONICAL_REPLAY: na("no block hash or slot in the answer: a replayed old body is the STALE_HEAD cell"),
    PIN_IGNORED: na("no pinned read"),
    REORG_BETWEEN_READS: na("one GET per refresh; no second read to skew against"),
    NULL_FIELD_COERCION: refused("LIVE_READ_MALFORMED", async () => {
      // P95 is null: never read as 0
      return tipVerdict(jitoTipFloorFetch({ raw: '[{"time":"2026-12-07T00:00:00Z","landed_tips_50th_percentile":0.00001,"landed_tips_75th_percentile":0.00005,"landed_tips_95th_percentile":null}]' }));
    }),
    LOOKALIKE_OBJECT: na("a fixed https endpoint; no contract or object identity"),
    OMITTED_ROWS: refused("LIVE_READ_MALFORMED", async () => {
      // the percentile row is dropped: an empty array
      return tipVerdict(jitoTipFloorFetch({ rows: [] }));
    }),
    PAGE_CAP_SPLIT: na("no paginated read"),
    PRE_EVENT_STAMP: na("the feed stamps reads with its own monotonic clock; the row's own time is the STALE_HEAD cell"),
    LYING_ARMED_PROOF: na("the feed has no armed-start proof"),
  },
};

defineAttackMatrix({ bot: "sol_jito_bot", readers: [snapshotRow, headRow, cacheRow, tipRow] });

/**
 * W69 live-input attack matrix + quorum trust suite, sol_jito_bot (Lane B).
 *
 * Every live on-chain / relay reader of this bot against every attack class of tests/node/live_input_attack_sim.mjs,
 * over the Solana transport of tests/node/live_input_attack_sim_solana.mjs. Rows:
 *   1. the live pool snapshot as the runner builds it (createRunnerOpportunityProducer -> createLiveSnapshotRefreshSource
 *      -> fetchLivePoolSnapshot over createSnapshotRpcClient) priced by the producer against the scan head
 *   2. the scan head (createSolanaReadOnlyRpcClient.fetchChainHead: slot, blockhash, p75 priority fee)
 *   3. the speed-stack head cache (createBlockhashLeaderCache: blockhash, block height, priority fees -> getChainHead)
 *   4. the Jito tip-floor feed (createLiveTipFloorFeed -> resolve): the P50 / P75 / P95 floors the tip calibrator bids from
 * A cell is decided at the reader's own boundary: the opportunities, head or floors it returns to the runner.
 * Every RPC and HTTP endpoint is the simulator; the bot is disarmed (SOL_JITO_LIVE_ARMED=0) and nothing is signed or sent.
 */
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { createBlockhashLeaderCache } from "../../blockhash_leader_cache.mjs";
import { createLiveTipFloorFeed } from "../../jito_tip_floor_feed.mjs";
import { KAMINO_FRACTION_ONE, KAMINO_MAIN_MARKET } from "../../lending_liq_scanner.mjs";
import { SUPPORTED_LSTS } from "../../lst_clmm_scanner.mjs";
import * as W from "../../live_pool_snapshot_writer.mjs";
import { createRunnerOpportunityProducer, loadRunnerConfig } from "../../sol_jito_runner.mjs";
import { createSolLiveRuntime } from "../../sol_live_executor.mjs";
import { solanaSignerFromSeed } from "../../sol_live_tx_signer.mjs";
import { createSolanaReadOnlyRpcClient } from "../../sol_rpc_safety.mjs";
import { FAKE_FALLBACK_RPC_URL, FAKE_RPC_URL, createFakeSolanaNetwork, seedFor } from "../helpers/fake_solana_network.mjs";
import { defineAttackMatrix, na, observe, outcome, refused } from "../../../tests/node/live_input_attack_sim.mjs";
import { SolTransportDown, createSolanaNode, createSolanaWorld, jitoTipFloorFetch, solPersona, solanaFetch, tipFloorRow } from "../../../tests/node/live_input_attack_sim_solana.mjs";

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
 * One runner producer cycle: tests `createLiveSnapshotRefreshSource -> fetchLivePoolSnapshot -> producer` at its own
 * boundary (`scanHead = HEAD`), or across both planes (`scanHead = null`, resolving head via `fetchChainHead(nodes)`).
 */
async function produce(nodes, { urls = URLS, scanHead = HEAD } = {}) {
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
const snapshotRow = {
  id: "sol_jito_bot/sol_jito_runner.createLiveSnapshotRefreshSource -> live_pool_snapshot_writer.fetchLivePoolSnapshot -> producer",
  decision: "pool, stake-pool and KLend reserve state the live producer prices KLend flash LST round trips from (lstOpportunities for the armed scanner)",
  baseline: async () => {
    const dislocatedW = solWorld({ tick: DISLOCATED_TICK });
    const edge = await produce([solPersona.honest(dislocatedW), solPersona.honest(dislocatedW)], { scanHead: null });
    if (!edge.ok || edge.producedCount < 1) throw new Error(`a real 2 % dislocation must be produced: ${jsonBig({ ok: edge.ok, reason: edge.reason, detail: edge.detail, rej: edge.rejections })}`);
    const fairW = solWorld();
    const flat = await produce([solPersona.honest(fairW), solPersona.honest(fairW)], { scanHead: null });
    if (!flat.ok || flat.producedCount !== 0) throw new Error(`a pool at fair value must produce nothing: ${jsonBig({ ok: flat.ok, reason: flat.reason, n: flat.producedCount })}`);
  },
  cells: {
    SINGLE_PROVIDER: refused("SNAPSHOT_QUORUM_UNMET", async () => {
      // two URLs on one host are one provider: no quorum, whatever it serves
      const hostile = solPersona.forked(solWorld(), { edit: dislocate });
      return snapshotVerdict([hostile, hostile], { urls: ONE_HOST });
    }),
    FORKED_HEAD: refused("SNAPSHOT_PROVIDER_DISAGREEMENT", async () => {
      // the fork's Orca pool bytes differ from the honest provider's at the same slot
      const w = solWorld();
      return snapshotVerdict([solPersona.forked(w, { edit: dislocate }), solPersona.honest(w)]);
    }),
    STALE_HEAD: refused("SNAPSHOT_STALE", async () => {
      // even handed the lagging head (HEAD-25), the snapshot's own quorum head is HEAD: the stale view is dropped
      const w = solWorld();
      const oldOrca = new Map(orcaAccounts(DISLOCATED_TICK));
      const newOrca = new Map(orcaAccounts(FAIR_TICK));
      for (const a of new Set([...oldOrca.keys(), ...newOrca.keys()])) {
        w.canon.accounts.set(a, (slot) => (slot <= HEAD - 10 ? oldOrca.get(a) : newOrca.get(a)) ?? null);
      }
      return snapshotVerdict([solPersona.stale(w), solPersona.honest(w)], { scanHead: HEAD - 25 });
    }),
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
  const w = solWorld();
  const honest = await client([solPersona.honest(w), solPersona.honest(w)]).fetchChainHead("confirmed");
  return observe(() => client(nodes, urls).fetchChainHead("confirmed"), (h) => {
    dump("head", headFp(h));
    if (!h.slot) return outcome.refused("NO_RPC_HEAD", "runScanOnce skips the producer on a zero head slot");
    if (headFp(h) === headFp(honest)) return outcome.noEffect("head identical to the all-honest read");
    return outcome.accepted(`head ${headFp(h)} vs honest ${headFp(honest)}`);
  });
}
const headRow = {
  id: "sol_jito_bot/sol_rpc_safety.createSolanaReadOnlyRpcClient.fetchChainHead (scan head)",
  decision: "the scan head slot the producer and scanner gate freshness on, and the p75 priority fee every candidate is priced with",
  baseline: async () => {
    const w = solWorld();
    const h = await client([solPersona.honest(w), solPersona.honest(w)]).fetchChainHead("confirmed");
    if (h.slot !== BigInt(HEAD) || h.p75MicroLamportsPerCu < 1n || !h.blockhash) throw new Error(headFp(h));
  },
  cells: {
    SINGLE_PROVIDER: refused("HEAD_QUORUM_UNMET", async () => {
      const hostile = solPersona.forked(solWorld(), { feeAt: (s) => 50 * (5_000 + (s % 20) * 1_000) });
      return headVerdict([hostile, hostile], { urls: ONE_HOST });
    }),
    FORKED_HEAD: refused("HEAD_PROVIDER_DISAGREEMENT", async () => {
      const w = solWorld();
      return headVerdict([solPersona.forked(w, { feeAt: (s) => 50 * (5_000 + (s % 20) * 1_000) }), solPersona.honest(w)]);
    }),
    STALE_HEAD: refused("STALE_HEAD", async () => {
      const w = solWorld();
      return headVerdict([solPersona.stale(w), solPersona.honest(w)]);
    }),
    UNATTESTED_READ: refused("HEAD_CONTEXT_SLOT_MISSING", async () => {
      // getLatestBlockhash without context.slot is refused rather than unbound from slot
      const w = solWorld();
      return headVerdict([solPersona.unattested(w), solPersona.honest(w)]);
    }),
    LIAR_WINS_PIN: na("cross-provider blockhash agreement at maxSlot refuses any unconfirmed fork claim (the FORKED_HEAD cell)"),
    BASE_FEE_SPOOF: refused("HEAD_FEE_DISAGREEMENT", async () => {
      const w = solWorld();
      return headVerdict([solPersona.feeSpoofer(w, { fee: 5_000_000 }), solPersona.honest(w)]);
    }),
    OLD_CANONICAL_REPLAY: refused("BLOCKHASH_EXPIRED", async () => {
      const w = solWorld();
      return headVerdict([solPersona.blockhashReplayer(w, { back: 200 }), solPersona.honest(w)]);
    }),
    PIN_IGNORED: na("fetchChainHead sends tip reads and confirms blockhash agreement at the highest context slot"),
    REORG_BETWEEN_READS: refused("HEAD_SLOT_SKEW", async () => {
      const w = solWorld();
      return headVerdict([solPersona.liar(w, { lie: (m, out) => (m === "getSlot" ? out + 40 : out) }), solPersona.honest(w)]);
    }),
    NULL_FIELD_COERCION: refused(/^UNNAMED_THROW:/, async () => {
      // a null prioritizationFee is never read as 0: the strict BigInt parse throws (fail closed, no code of its own)
      const w = solWorld();
      return headVerdict([solPersona.liar(w, { lie: (m, out) => (m === "getRecentPrioritizationFees" ? out.map((r, i) => (i === 0 ? { ...r, prioritizationFee: null } : r)) : out) }), solPersona.honest(w)]);
    }),
    LOOKALIKE_OBJECT: na("the head reads no contract or account identity"),
    OMITTED_ROWS: refused("HEAD_FEE_WINDOW_INCOMPLETE", async () => {
      const w = solWorld();
      return headVerdict([solPersona.liar(w, { lie: (m, out) => (m === "getRecentPrioritizationFees" ? [...out].sort((a, b) => a.prioritizationFee - b.prioritizationFee).slice(0, 5) : out) }), solPersona.honest(w)]);
    }),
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
  return { head: cache.getChainHead({ nowMs: now }), bh: cache.getBlockhash({ nowMs: now }), fees: cache.getFees() };
}
const cacheFp = (h) => jsonBig({ slot: h.slot, blockHeight: h.blockHeight, blockhash: h.blockhash, lastValid: h.lastValidBlockHeight, p50: h.p50MicroLamportsPerCu, p75: h.p75MicroLamportsPerCu });
async function cacheVerdict(nodes, opts = {}) {
  const w = solWorld();
  const honest = (await cacheHead([solPersona.honest(w), solPersona.honest(w)])).head;
  const { head, bh, fees } = await cacheHead(nodes, opts);
  dump("cache", { head: head && cacheFp(head), bh, fees });
  if (!head) return outcome.refused(!bh.ok ? bh.reason : fees.reason);
  if (!head.slot) return outcome.refused("NO_RPC_HEAD", "runScanOnce skips the producer on a zero head slot");
  if (cacheFp(head) === cacheFp(honest)) return outcome.noEffect("cached head identical to the all-honest read");
  return outcome.accepted(`cached head ${cacheFp(head)} vs honest ${cacheFp(honest)}`);
}
const cacheRow = {
  id: "sol_jito_bot/blockhash_leader_cache.createBlockhashLeaderCache.getChainHead (speed-stack head)",
  decision: "the warm head (slot, blockhash, block height, p75 fee) runScanOnce uses instead of fetchChainHead, and the blockhash live transactions are built on",
  baseline: async () => {
    const w = solWorld();
    const { head } = await cacheHead([solPersona.honest(w), solPersona.honest(w)]);
    if (!head || head.slot !== BigInt(HEAD) || head.p75MicroLamportsPerCu < 1n) throw new Error(jsonBig(head));
  },
  cells: {
    SINGLE_PROVIDER: refused("HEAD_QUORUM_UNMET", async () => {
      const hostile = solPersona.forked(solWorld(), { feeAt: (s) => 50 * (5_000 + (s % 20) * 1_000) });
      return cacheVerdict([hostile, hostile], { urls: ONE_HOST });
    }),
    FORKED_HEAD: refused("HEAD_PROVIDER_DISAGREEMENT", async () => {
      const w = solWorld();
      return cacheVerdict([solPersona.forked(w, { feeAt: (s) => 50 * (5_000 + (s % 20) * 1_000) }), solPersona.honest(w)]);
    }),
    STALE_HEAD: refused("STALE_HEAD", async () => {
      const w = solWorld();
      return cacheVerdict([solPersona.stale(w), solPersona.honest(w)]);
    }),
    UNATTESTED_READ: refused("HEAD_CONTEXT_SLOT_MISSING", async () => {
      // getLatestBlockhash without context.slot is refused at quorum refresh
      const w = solWorld();
      return cacheVerdict([solPersona.unattested(w), solPersona.honest(w)]);
    }),
    LIAR_WINS_PIN: na("cross-provider blockhash agreement at maxSlot refuses any unconfirmed fork claim (the FORKED_HEAD cell)"),
    BASE_FEE_SPOOF: refused("HEAD_FEE_DISAGREEMENT", async () => {
      const w = solWorld();
      return cacheVerdict([solPersona.feeSpoofer(w, { fee: 5_000_000 }), solPersona.honest(w)]);
    }),
    OLD_CANONICAL_REPLAY: refused("BLOCKHASH_EXPIRED", async () => {
      // the canonical blockhash of the slot 200 back: its lastValidBlockHeight is below the current height
      const w = solWorld();
      return cacheVerdict([solPersona.blockhashReplayer(w, { back: 200 }), solPersona.honest(w)]);
    }),
    PIN_IGNORED: na("the cache confirms tip blockhash agreement across >= 2 providers"),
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
    OMITTED_ROWS: refused("HEAD_FEE_WINDOW_INCOMPLETE", async () => {
      const w = solWorld();
      return cacheVerdict([solPersona.liar(w, { lie: (m, out) => (m === "getRecentPrioritizationFees" ? [...out].sort((a, b) => a.prioritizationFee - b.prioritizationFee).slice(0, 5) : out) }), solPersona.honest(w)]);
    }),
    PAGE_CAP_SPLIT: na("no paginated read"),
    PRE_EVENT_STAMP: na("the cache carries no event-relative stamp; its PC-clock age is the STALE_HEAD cell"),
    LYING_ARMED_PROOF: na("the cache has no armed-start proof"),
  },
};

// =====================================================================================================================
// Row 4: the Jito tip-floor feed
// =====================================================================================================================
const FIXED = Object.freeze({ tipFloorP50Lamports: 10_000n, tipFloorP75Lamports: 50_000n, tipFloorP95Lamports: 200_000n });
const TIP_NOW_MS = Date.parse("2026-12-07T00:00:10Z");
async function tipFloor(fetchImpl) {
  const feed = createLiveTipFloorFeed({ fetchImpl, monoNowMs: () => 1_000, nowMs: () => TIP_NOW_MS, setIntervalFn: () => null, clearIntervalFn: () => {} });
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
    SINGLE_PROVIDER: refused("LIVE_TIP_FLOOR_JUMP", async () => {
      // 0.5 / 0.6 / 0.9 SOL: > 200x the owner's fixed floors, so the fixed floors are used (#822 review 2: a deflated
      // triple only lowers the bid, never below Jito's minimum tip, so it is no longer a jump)
      return tipVerdict(jitoTipFloorFetch({ rows: [tipFloorRow({ p50: "0.5", p75: "0.6", p95: "0.9" })] }));
    }),
    FORKED_HEAD: na("one fixed endpoint: there is no second provider to disagree with (the SINGLE_PROVIDER cell)"),
    STALE_HEAD: refused("LIVE_READ_STALE", async () => {
      // a frozen cache keeps serving a row stamped 6 hours ago: its own `time` is older than maxAgeMs
      return tipVerdict(jitoTipFloorFetch({ rows: [tipFloorRow({ p50: "0.000001", p75: "0.000002", p95: "0.000003", time: "2026-12-06T18:00:00Z" })] }));
    }),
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

test("W69 armed preflight guard: >= 2 distinct RPC hosts required at armed start before touching key or network", async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-sol-trust-"));
  const lockDir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-sol-lock-"));
  try {
    const seed = seedFor("w69-two-host-operator");
    const signer = solanaSignerFromSeed(seed);
    const net = createFakeSolanaNetwork();
    net.setAccount(signer.publicKey, { lamports: 5n * SOL });
    const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmpDir });
    const validArmedBase = {
      SOL_JITO_LIVE_ARMED: "1",
      APEX_SOL_PRIVATE_KEY: JSON.stringify([...seed, ...signer.publicKeyBytes]),
      SOL_JITO_BLOCK_ENGINE_REGIONS: "frankfurt",
      SOL_JITO_KLEND_FLASH_FEE_BPS: "0",
    };

    const control = await createSolLiveRuntime({
      env: { ...validArmedBase, SOL_RPC_PRIMARY_URL: FAKE_RPC_URL, SOL_RPC_FALLBACK_URL: FAKE_FALLBACK_RPC_URL },
      cfg,
      fetchImpl: net.fetch,
      signerLockDir: lockDir,
      haltPaths: [],
    });
    control.release();

    let fetches = 0;
    for (const badEnv of [
      { ...validArmedBase, SOL_RPC_PRIMARY_URL: FAKE_RPC_URL },
      { ...validArmedBase, SOL_RPC_PRIMARY_URL: ONE_HOST[0], SOL_RPC_FALLBACK_URL: ONE_HOST[1] },
    ]) {
      await assert.rejects(
        () =>
          createSolLiveRuntime({
            env: badEnv,
            cfg,
            fetchImpl: async () => {
              fetches += 1;
              throw new Error("must not fetch");
            },
            signerLockDir: lockDir,
            haltPaths: [],
          }),
        (err) => Array.isArray(err.problems) && err.problems.some((p) => p.startsWith("ARMED_SOL_NEEDS_TWO_RPC_HOSTS")),
      );
    }
    assert.equal(fetches, 0);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
    fs.rmSync(lockDir, { recursive: true, force: true });
  }
});

test("W69 parallel quorum latency budget: 2-provider fetchChainHead fires 1 parallel RTT wave across both hosts", async () => {
  let inFlight = 0;
  let waves = 0;
  const activeHosts = new Set();
  let maxConcurrentHosts = 0;
  const w = solWorld();
  const baseFetch = routes([solPersona.honest(w), solPersona.honest(w)], URLS);
  const fetchImpl = async (url, init) => {
    if (inFlight === 0) waves += 1;
    inFlight += 1;
    activeHosts.add(new URL(String(url)).host);
    if (activeHosts.size > maxConcurrentHosts) maxConcurrentHosts = activeHosts.size;
    await new Promise((r) => setImmediate(r));
    try {
      return await baseFetch(url, init);
    } finally {
      inFlight -= 1;
      if (inFlight === 0) activeHosts.clear();
    }
  };
  const rpc = createSolanaReadOnlyRpcClient({ rpcUrls: URLS, fetchImpl, env: ENV0, nowFn: () => NOW_MS });
  const head = await rpc.fetchChainHead("confirmed");
  assert.equal(head.slot, BigInt(HEAD));
  assert.deepEqual({ waves, maxConcurrentHosts }, { waves: 1, maxConcurrentHosts: 2 });
});

test("W69 cross-plane STALE_HEAD: with SOL_JITO_SNAPSHOT_RPC_URLS inheriting [stale, honest], the scan head refuses STALE_HEAD so runScanOnce never hands the producer the lagging head", async () => {
  const w = solWorld();
  await assert.rejects(client([solPersona.stale(w), solPersona.honest(w)]).fetchChainHead("confirmed"), (err) => err?.code === "STALE_HEAD");
  const r = await produce([solPersona.stale(w), solPersona.honest(w)], { scanHead: null });
  assert.equal(r.ok, false);
  assert.equal(r.reason, "NO_RPC_HEAD");
  assert.equal(r.producedCount, 0);
});

// =====================================================================================================================
// W69 snapshot quorum: the five ways a sibling quorum fix failed review, at fetchLivePoolSnapshot's own boundary
// =====================================================================================================================
const URLS3 = [...URLS, "https://third-provider.invalid/rpc"];
const snap = (nodes, { nowMs = NOW_MS } = {}) => W.fetchLivePoolSnapshot({ config: WRITER_CONFIG, rpcUrls: URLS3.slice(0, nodes.length), fetchImpl: routes(nodes, URLS3), nowMs: () => nowMs });
const code = (c) => (err) => err?.code === c;
const editAccount = (address, mutate) => (m) => {
  const acc = m.get(address);
  const data = Buffer.from(acc.data);
  mutate(data);
  m.set(address, { ...acc, data });
};

test("W69 snapshot quorum 1. A vs B, never A vs A: a forged pool, stake pool or KLend reserve is refused in every provider position", async () => {
  const w = solWorld();
  const forks = {
    pool: () => solPersona.forked(w, { edit: dislocate, label: "pool" }),
    stakePool: () => solPersona.forked(w, { edit: editAccount(STAKE_POOL, (d) => { d[d.length - 9] ^= 1; }), label: "stake" }),
    reserve: () => solPersona.forked(w, { edit: editAccount(RESERVE, (d) => d.writeBigUInt64LE(300_000n * SOL, 224)), label: "reserve" }),
  };
  for (const [name, make] of Object.entries(forks)) {
    for (const nodes of [[make(), solPersona.honest(w)], [solPersona.honest(w), make()], [solPersona.honest(w), solPersona.honest(w), make()]]) {
      await assert.rejects(snap(nodes), code("SNAPSHOT_PROVIDER_DISAGREEMENT"), `${name} at position ${nodes.findIndex((n) => n.name === "forked")}`);
    }
  }
  // both provider views were actually read (each provider got its own getMultipleAccounts calls)
  const a = solPersona.honest(w);
  const b = solPersona.honest(w);
  await snap([a, b]);
  assert.ok(a.count("getMultipleAccounts") >= 2 && b.count("getMultipleAccounts") >= 2);
});

test("W69 snapshot quorum 2. honest providers one slot apart are confirmed at the LOWER slot, and a real edge still prices", async () => {
  const w = solWorld({ tick: DISLOCATED_TICK });
  for (const nodes of [[solPersona.stale(w, { slotsBehind: 1 }), solPersona.honest(w)], [solPersona.honest(w), solPersona.stale(w, { slotsBehind: 1 })]]) {
    const doc = await snap(nodes);
    assert.equal(doc.slot, BigInt(HEAD - 1), "the lower common slot");
    assert.equal(doc.headSlot, BigInt(HEAD), "the quorum's newest head");
  }
  const r = await produce([solPersona.stale(w, { slotsBehind: 1 }), solPersona.honest(w)]);
  assert.equal(r.ok, true);
  assert.ok(r.producedCount >= 1, "the genuine 2 % dislocation is still produced");
  // but a fork one slot behind is not confirmed by the honest provider ahead of it
  await assert.rejects(snap([solPersona.forked(w, { edit: (m) => dislocate(m) || editAccount(ORCA, (d) => { d[60] ^= 1; })(m), lead: -1, label: "fork-1" }), solPersona.honest(w)]), code("SNAPSHOT_PROVIDER_DISAGREEMENT"));
});

test("W69 snapshot quorum 3. a provider that was down is asked again on the next read (never remembered as down)", async () => {
  const w = solWorld();
  let down = true;
  const flaky = createSolanaNode({ view: w.canon, name: "flaky", hooks: { request: () => { if (down) throw new SolTransportDown(); return undefined; } } });
  const nodes = [flaky, solPersona.honest(w)];
  const fetchImpl = routes(nodes, URLS3);
  const read = () => W.fetchLivePoolSnapshot({ config: WRITER_CONFIG, rpcUrls: URLS, fetchImpl, nowMs: () => NOW_MS });
  await assert.rejects(read(), code("SNAPSHOT_QUORUM_UNMET"));
  down = false;
  const doc = await read();
  assert.equal(doc.slot, BigInt(HEAD));
});

test("W69 snapshot quorum 4. equivalent encodings agree: non-canonical base64 padding bits and different lamports / rentEpoch metadata", async () => {
  const w = solWorld();
  const honest = await snap([solPersona.honest(w), solPersona.honest(w)]);
  let flipped = 0;
  const reencode = solPersona.liar(w, {
    name: "reencoder",
    lie: (m, out) => {
      if (m !== "getMultipleAccounts") return undefined;
      return {
        ...out,
        value: out.value.map((a) => {
          if (!a) return a;
          let b64 = a.data[0];
          // same bytes: the last data character before "==" carries 4 ignored bits; flip them
          if (b64.endsWith("==")) {
            const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
            const i = alphabet.indexOf(b64.at(-3));
            b64 = `${b64.slice(0, -3)}${alphabet[(i & ~15) | (~i & 15)]}==`;
            flipped += 1;
          }
          return { ...a, data: [b64, "base64"], lamports: a.lamports + 1, rentEpoch: 0 };
        }),
      };
    },
  });
  for (const nodes of [[reencode, solPersona.honest(w)], [solPersona.honest(w), reencode]]) {
    assert.equal(W.serializeSnapshot(await snap(nodes)), W.serializeSnapshot(honest));
  }
  assert.ok(flipped > 0, "some account data was re-encoded");
});

test("W69 snapshot quorum 5. a missing answer is never agreement: an absent account, a silent provider, one provider", async () => {
  const w = solWorld();
  const hides = solPersona.forked(w, { edit: (m) => m.delete(STAKE_POOL), label: "hides" });
  await assert.rejects(snap([solPersona.honest(w), hides]), code("SNAPSHOT_PROVIDER_DISAGREEMENT"));
  await assert.rejects(snap([hides, solPersona.honest(w)]), code("SNAPSHOT_PROVIDER_DISAGREEMENT"));
  await assert.rejects(snap([solPersona.down(w), solPersona.honest(w)]), code("SNAPSHOT_QUORUM_UNMET"));
  await assert.rejects(snap([solPersona.honest(w), solPersona.down(w)]), code("SNAPSHOT_QUORUM_UNMET"));
  await assert.rejects(snap([solPersona.honest(w)]), code("SNAPSHOT_QUORUM_UNMET"));
});

test("W69 snapshot quorum 6 (#822 review 2). a different Clock at the SAME slot is refused, and no opportunity is produced", async () => {
  const w = solWorld({ tick: DISLOCATED_TICK });
  /** A provider whose Clock lies about the unix time by `dt` seconds (same slot, same epoch, every other byte honest). */
  const clockLiar = (dt, lead = 0) =>
    solPersona.forked(w, {
      lead,
      label: `clock${dt}`,
      edit: (m) => m.set(W.SYSVAR_CLOCK_ADDRESS, (slot) => {
        const c = clockAt(slot);
        const data = Buffer.from(c.data);
        data.writeBigInt64LE(data.readBigInt64LE(32) + BigInt(dt), 32);
        return { ...c, data };
      }),
    });
  for (const dt of [1, 3, -2]) {
    for (const nodes of [[clockLiar(dt), solPersona.honest(w)], [solPersona.honest(w), clockLiar(dt)], [solPersona.honest(w), solPersona.honest(w), clockLiar(dt)]]) {
      await assert.rejects(snap(nodes), code("SNAPSHOT_PROVIDER_DISAGREEMENT"), `Clock +${dt} s at position ${nodes.findIndex((n) => n.name === "forked")}`);
    }
    // the producer cycle refuses instead of pricing the real edge on an unconfirmed chain time
    const r = await produce([clockLiar(dt), solPersona.honest(w)]);
    assert.equal(r.ok, false);
    assert.equal(r.reason, "SNAPSHOT_PROVIDER_DISAGREEMENT");
    assert.equal(r.producedCount, 0);
  }
  // one slot apart, a Clock that goes back in time or jumps more than 1 s per slot (+1 s) is refused too
  for (const dt of [-5, 3]) {
    for (const nodes of [[clockLiar(dt, -1), solPersona.honest(w)], [solPersona.honest(w), clockLiar(dt, -1)]]) {
      await assert.rejects(snap(nodes), code("SNAPSHOT_PROVIDER_DISAGREEMENT"), `Clock ${dt} s one slot behind`);
    }
  }
  // honest baseline: identical Clocks at the same slot still produce the real edge
  const ok = await produce([solPersona.honest(w), solPersona.honest(w)]);
  assert.equal(ok.ok, true);
  assert.ok(ok.producedCount >= 1);
});

test("W69 snapshot chain time: providers that agree on an old state are refused by the Clock's own time, not re-stamped as now", async () => {
  const w = solWorld();
  // both providers 25 slots (~10 s) behind and consistent with each other: slot quorum passes, chain time does not
  await assert.rejects(snap([solPersona.stale(w), solPersona.stale(w)]), code("SNAPSHOT_STALE"));
  await assert.rejects(snap([solPersona.honest(w), solPersona.honest(w)], { nowMs: NOW_MS - 10_000 }), code("SNAPSHOT_FUTURE_DATED"));
  assert.equal((await snap([solPersona.honest(w), solPersona.honest(w)], { nowMs: NOW_MS + 5_000 })).slot, BigInt(HEAD), "inside the 6 s bound");
});

test("W69 snapshot quorum 7 (#822 round 3). two different Clocks at the same slot ABOVE the lowest view are refused (third provider one slot behind)", async () => {
  const w = solWorld({ tick: DISLOCATED_TICK });
  const clockLiar = (dt) =>
    solPersona.forked(w, {
      label: `clock${dt}`,
      edit: (m) => m.set(W.SYSVAR_CLOCK_ADDRESS, (slot) => {
        const c = clockAt(slot);
        const data = Buffer.from(c.data);
        data.writeBigInt64LE(data.readBigInt64LE(32) + BigInt(dt), 32);
        return { ...c, data };
      }),
    });
  const behind = () => solPersona.stale(w, { slotsBehind: 1 });
  // each Clock at HEAD is a valid +1 slot step from the view one slot behind; the two at HEAD disagree with each other
  for (const dt of [1, 2]) {
    for (const nodes of [[behind(), solPersona.honest(w), clockLiar(dt)], [solPersona.honest(w), clockLiar(dt), behind()], [clockLiar(dt), behind(), solPersona.honest(w)]]) {
      await assert.rejects(snap(nodes), code("SNAPSHOT_PROVIDER_DISAGREEMENT"), `Clock +${dt} s at HEAD, order ${nodes.map((n) => n.name).join(",")}`);
    }
    const r = await produce([behind(), solPersona.honest(w), clockLiar(dt)], { urls: URLS3 });
    assert.equal(r.ok, false);
    assert.equal(r.reason, "SNAPSHOT_PROVIDER_DISAGREEMENT");
    assert.equal(r.producedCount, 0);
  }
  // honest baseline: the same layout with one Clock at HEAD is served at the lower slot
  assert.equal((await snap([behind(), solPersona.honest(w), solPersona.honest(w)])).slot, BigInt(HEAD - 1));
});

/**
 * APEX W69 (Lane B) — Aave v3 borrower discovery + 2-provider health scan on Ethereum (1), Base (8453) and Arbitrum
 * (42161). READ-ONLY: nothing here reads a key, signs or sends (LIVE_BROADCAST_CAPABLE = false).
 *
 * Discovery reuses the W69 durable Morpho borrower index (evm_hidden_edges_bot/morpho_borrower_indexer.mjs) with the
 * Aave v3 event profile: every Pool `Borrow` log (topic2 = onBehalfOf, the account that owes the debt; Aave v3 debt can
 * only be opened by executeBorrow, which emits it) is one sighting, read on >= 2 distinct providers that must agree
 * (quorumBorrowLogs, confirmPin before and after each range), with the durable cursor and the reorg re-read of that
 * module. Its prune drops a borrower whose pinned, quorum-agreed getUserAccountData().totalDebtBase is 0.
 *
 * Per cycle, per chain (state transitions):
 *   CONFIG  (r2) a chain whose KEEPER_AAVE_V3_RPC_URLS_<id> names < 2 distinct providers (or an unusable URL) is refused
 *           ALONE: RPC_PROVIDERS_INSUFFICIENT every cycle, no I/O, no candidates; the other chains and the rest of the
 *           keeper run as configured (never an exit for one chain's providers)
 *   LOAD    the stored borrower set (local file; a corrupt / foreign / symlinked file -> INDEX_ERROR, nothing scanned)
 *   PIN     openScanQuorum: every provider's head in ONE parallel round; < 2 fresh answers, a stale or future head, a
 *           hash disagreement or a stale pin -> that code, no candidates (fail closed)
 *   CURSOR  (r2, r3) the agreed pin must contain the durable index cursor. The index file stores, in the same atomic
 *           save as the cursor, its anchor: the agreed pin { block, hash } on which the committed range was confirmed
 *           (anchor.block >= cursor). Checked in order, each -> no candidates and a reconciling index run at once:
 *             pin below the cursor                                  -> INDEX_AHEAD_OF_HEAD
 *             the file says `reconciling` (reorg evidence persisted) -> RECONCILING_INDEX
 *             a cursor with no anchor (unknown ancestry)            -> CURSOR_UNANCHORED
 *             pin at the anchor's height with another hash, or a pin below the anchor (same-height fork / the agreed
 *             head went back), or a pin past it whose scan providers name another hash for the anchor block (read in
 *             the same round as the health batch)                  -> REORG_BELOW_CURSOR
 *           r4 (Codex r3): the refusal itself persists the evidence (markReorgEvidence: `reconciling: true`, one
 *           synchronous atomic save) BEFORE the scan returns, whatever index run is in flight or queued; that run's
 *           commits keep the flag (they never write it back off). RECONCILING_INDEX (already on disk) records nothing.
 *           A reconciling run (indexer `reconcile`, started after the evidence) then re-reads the
 *           reorg window (rewinding through the lookback when the pin is below the cursor); only a chunk agreed by
 *           >= 2 providers that confirm the pin's hash clears it, in the same save that moves the cursor and anchor.
 *           A failed, short or interrupted re-read (DISCOVERY_BEHIND, RANGE_LIMIT_AT_FLOOR, a crash, a restart)
 *           leaves it set: candidates return only after an agreed re-read past the fork point (r3, #830)
 *   SCAN    getUserAccountData for every stored borrower in ONE parallel Multicall3 round per provider (all chunks in
 *           flight at once, up to 64 x 146 = 9,344 borrowers), pinned to the pin's hash, each batch attesting chain id,
 *           block number, timestamp and BASEFEE; any row that differs between providers -> SCAN_STATE_MISMATCH, no
 *           candidates
 *   CLASSIFY exact BigInt: liquidatable iff totalDebtBase > 0 and healthFactor < 1e18 (ValidationLogic: HF == 1e18 is
 *           NOT liquidatable); a row that reverted or does not decode to 6 uint256 is `unreadable`, never a candidate
 *   INDEX   in the background (never awaited by the cycle, at most one run in flight per chain, at most one start per
 *           indexEveryMs; r4: an ordinary run starts only once the pin's ancestry holds the anchor, i.e. after the
 *           refusals above): advance the log index to the same pin and prune zero-debt borrowers. A borrower it finds
 *           is health-scanned from the next cycle on.
 * Latency: the scan adds exactly 2 parallel rounds per provider (head, then one multicall round) for up to 9,344
 * borrowers (ceil(n / 9,344) multicall rounds beyond); the log index never sits on the cycle's path. `timing` reports
 * headMs / healthMs / healthRounds per chain.
 * SIZE    (W69 PR 2, aave_v3_liquidation_inputs.mjs) the top MAX_SIZED_CANDIDATES candidates, through this same
 *         quorum and pin, in ONE more parallel round per provider: `candidate.sizing` (planner input + plan, status only)
 * Output: candidates (a disarmed target list: no livePlan, so nothing reaches the signer; the keeper runner records
 * them in keeper_status.json only). Close factor: `closeFactorBpsMin` is the Aave v3.3 rule at ACCOUNT level (100 %
 * when HF <= 0.95e18 or the account's whole debt or collateral is under $2,000, so every reserve's is); a reserve pair
 * can still allow 100 % where this says 50 % (its own debt or collateral under $2,000), so it is a lower bound.
 * Failure modes: provider down / lying / lagging -> no candidates this cycle (never a guess); crash mid-index -> the
 * file holds the last agreed range; index behind head (backfill) -> `indexComplete: false` (known borrowers only).
 * Memory (r2): every RPC reply is stream-read under AAVE_V3_MAX_RPC_RESPONSE_BYTES (makeRpc maxResponseBytes); a larger
 * Borrow-log reply is refused (RPC_RESPONSE_TOO_LARGE) and its range halved down to the indexer's floor
 * (RANGE_LIMIT_AT_FLOOR), so transient memory is bounded by the cap x in-flight replies, never by the reply size.
 * Restart (r3, r4): the anchor and the reconciling flag are on disk, written before the refusing scan returns (not when
 * a queued run starts), so a fresh process applies the same refusals before its first index run lands; nothing
 * reorg-related lives only in memory.
 */
import path from "node:path";

import {
  borrowersForMarket, loadBorrowerIndex, markReorgEvidence, reorgLookbackBlocksFor, runBorrowerIndexer,
} from "../evm_hidden_edges_bot/morpho_borrower_indexer.mjs";
import {
  SafetyError, defineFn, errText, eventTopic, makeFailoverRpc, openScanQuorum, quantityToBig, toQuantity,
} from "../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { createAaveV3Sizer } from "./aave_v3_liquidation_inputs.mjs";
import { HEALTH_FACTOR_LIQUIDATION_THRESHOLD, aaveCloseFactor } from "./flashloan_cascade_planner.mjs";

export const AAVE_V3_SCAN_SCHEMA = "apex.keepers_evm.aave_v3_borrower_scan.v1";
export const LIVE_BROADCAST_CAPABLE = false;

/**
 * Aave v3 Core Pools. Sources (checked 2026-12-09): bgd-labs/aave-address-book src/AaveV3{Ethereum,Base,Arbitrum}.sol
 * (POOL, POOL_ADDRESSES_PROVIDER), and on chain: PoolAddressesProvider.getPool() returns exactly this Pool on two
 * public RPCs per chain; every Pool answers POOL_REVISION() = 12. startBlock = the Pool proxy's creation block:
 *   1      Pool proxy creation tx 0xf2089a3c…723525d (Blockscout creation tx; its receipt on 2 RPCs): 16291127
 *   8453   first block with Pool proxy code (eth_getCode bisection on mainnet.base.org): 2357134
 *   42161  PoolAddressesProvider ProxyCreated(POOL, pool) log (tx 0xf73ad5eb…d236b5a9): 7742429
 * A Borrow log cannot predate its Pool, so no borrower lies before startBlock.
 */
export const AAVE_V3_DEPLOYMENTS = Object.freeze({
  1: Object.freeze({ pool: "0x87870bca3f3fd6335c3f4ce8392d69350b4fa4e2", addressesProvider: "0x2f39d218133afab8f2b819b1066c7e434ad94e9e", startBlock: 16_291_127n, blockTimeMs: 12_000n }),
  8453: Object.freeze({ pool: "0xa238dd80c259a72e81d7e4664a9801593f98d1c5", addressesProvider: "0xe20fcbdbffc4dd138ce8b2e6fbb6cb49777ad64d", startBlock: 2_357_134n, blockTimeMs: 2_000n }),
  42161: Object.freeze({ pool: "0x794a61358d6845594f94dc1db02a252b5b4814ad", addressesProvider: "0xa97684ead0e402dc232d5a977953df7ecbab3cdb", startBlock: 7_742_429n, blockTimeMs: 250n }),
});

/** IPool (aave-dao/aave-v3-origin): Borrow(address indexed reserve, address user, address indexed onBehalfOf, uint256
 * amount, InterestRateMode interestRateMode, uint256 borrowRate, uint16 indexed referralCode); the enum is uint8. */
export const AAVE_V3_BORROW_TOPIC0 = eventTopic("Borrow(address,address,address,uint256,uint8,uint256,uint16)");
export const GET_USER_ACCOUNT_DATA_FN = defineFn("getUserAccountData(address)", ["address"], ["uint256", "uint256", "uint256", "uint256", "uint256", "uint256"]);
/** One index entry for every reserve: topic1 (the reserve) is not filtered, the borrower is topic2. */
export const ALL_RESERVES_MARKET = `0x${"00".repeat(32)}`;
export const AAVE_V3_BORROW_EVENT = Object.freeze({
  topic0: AAVE_V3_BORROW_TOPIC0, byMarket: false, positionFn: GET_USER_ACCOUNT_DATA_FN, positionArgs: (_id, a) => [a], debtOf: (v) => v[1],
});
/** r2: per-reply byte cap. A health chunk is ~100 kB; 2 MiB holds ~5,000 Borrow logs, and the index's 500-block floor
 * range is far below that on every listed chain. */
export const AAVE_V3_MAX_RPC_RESPONSE_BYTES = 2 * 1024 * 1024;
/** The production client of one chain: one failover client per distinct provider, every reply under the byte cap. */
export const aaveV3Rpc = (urls, chainId, extra = {}) => makeFailoverRpc(urls, { expectChainId: chainId, maxResponseBytes: AAVE_V3_MAX_RPC_RESPONSE_BYTES, ...extra });
const MC3_ROWS_PER_CALL = 146; // openScanQuorum's chunkSize 150 minus its 4 attested header views
export const MAX_SCAN_CONCURRENCY = 64;
export const MAX_CANDIDATES = 64;

export function aaveV3Deployment(chainId) {
  const d = AAVE_V3_DEPLOYMENTS[chainId];
  if (!d) throw new SafetyError("CHAIN_UNSUPPORTED", `no verified Aave v3 Pool for chain ${String(chainId).slice(0, 12)}`);
  return d;
}

/** Multicall chunks for n borrowers, all in flight at once (one round) up to MAX_SCAN_CONCURRENCY. */
export const scanConcurrencyFor = (n) => Math.min(MAX_SCAN_CONCURRENCY, Math.max(1, Math.ceil(n / MC3_ROWS_PER_CALL)));

/** One getUserAccountData row -> exact classification, or null when it is not 6 non-negative BigInts (unreadable). */
export function classifyAaveV3Account(v) {
  if (!Array.isArray(v) || v.length !== 6 || v.some((x) => typeof x !== "bigint" || x < 0n)) return null;
  const [totalCollateralBase, totalDebtBase, , currentLiquidationThreshold, ltv, healthFactor] = v;
  const liquidatable = totalDebtBase > 0n && healthFactor < HEALTH_FACTOR_LIQUIDATION_THRESHOLD;
  const closeFactorBpsMin = liquidatable
    ? aaveCloseFactor({ debt: { userDebt: totalDebtBase, price: 1n, unit: 1n }, collateral: { userBalance: totalCollateralBase, price: 1n, unit: 1n }, hf: healthFactor }).closeFactorBps
    : null;
  return { totalCollateralBase, totalDebtBase, currentLiquidationThreshold, ltv, healthFactor, liquidatable, closeFactorBpsMin };
}

/**
 * Health of `borrowers` through `quorum` (an openScanQuorum of this chain): one pinned callMany. Throws the quorum's
 * code on any disagreement or unattested batch. Candidates: largest totalDebtBase first (address on ties), at most
 * MAX_CANDIDATES.
 */
export async function scanAaveV3Health({ quorum, chainId, borrowers }) {
  const { pool } = aaveV3Deployment(chainId);
  const rows = await quorum.callMany(borrowers.map((a) => ({ target: pool, fn: GET_USER_ACCOUNT_DATA_FN, args: [a] })));
  if (rows.length !== borrowers.length) throw new SafetyError("MULTICALL_LENGTH_MISMATCH", "health rows do not match borrowers");
  let unreadable = 0;
  const liquidatable = [];
  rows.forEach((r, i) => {
    const c = r.ok ? classifyAaveV3Account(r.value) : null;
    if (!c) unreadable += 1;
    else if (c.liquidatable) liquidatable.push({ borrower: borrowers[i], ...c });
  });
  liquidatable.sort((a, b) => (a.totalDebtBase !== b.totalDebtBase ? (a.totalDebtBase > b.totalDebtBase ? -1 : 1) : a.borrower < b.borrower ? -1 : 1));
  return {
    block: quorum.head.number, blockHash: quorum.head.hash, scanned: borrowers.length, unreadable,
    liquidatableCount: liquidatable.length, candidates: liquidatable.slice(0, MAX_CANDIDATES),
  };
}

const flag01 = (env, k) => {
  const v = String(env[k] ?? "0").trim();
  if (v !== "0" && v !== "1") throw new RangeError(`${k} must be "0" or "1"`);
  return v === "1";
};
const intEnv = (env, k, dflt, min, max) => {
  const raw = String(env[k] ?? "").trim();
  if (raw === "") return dflt;
  const v = /^\d{1,12}$/.test(raw) ? Number(raw) : NaN;
  if (!(v >= min && v <= max)) throw new RangeError(`${k} must be an integer in [${min}, ${max}]`);
  return v;
};

/**
 * Env -> config, or null when KEEPER_AAVE_V3_DISCOVERY is not "1" (default 0: nothing is built or read). Each chain in
 * KEEPER_AAVE_V3_CHAINS (default 1,8453,42161) needs KEEPER_AAVE_V3_RPC_URLS_<chainId> naming >= 2 distinct providers
 * (registrable domains). r2: a chain without them (or with a URL its client refuses) is refused alone: its entry
 * carries `refused` (RPC_PROVIDERS_INSUFFICIENT, or the client's code) and no rpc, and reports that status every cycle
 * with no I/O, while the other chains scan. A malformed flag, chain list, start block or limit is still a RangeError
 * (main exits 2 before any I/O): those are typos in static config, not one chain's providers.
 * KEEPER_AAVE_V3_START_BLOCK_<chainId> may only move the backfill start LATER than the Pool's creation (it then misses
 * older borrowers, by the operator's choice).
 */
export function aaveV3DiscoveryConfig(env = {}, { stateDir, rpcFactory = aaveV3Rpc } = {}) {
  if (!flag01(env, "KEEPER_AAVE_V3_DISCOVERY")) return null;
  const ids = String(env.KEEPER_AAVE_V3_CHAINS ?? "1,8453,42161").split(",").map((s) => s.trim()).filter(Boolean);
  if (!ids.length || new Set(ids).size !== ids.length) throw new RangeError("KEEPER_AAVE_V3_CHAINS must list distinct chain ids");
  const chains = ids.map((id) => {
    const chainId = Number(id);
    const d = AAVE_V3_DEPLOYMENTS[chainId];
    if (!/^\d+$/.test(id) || !d) throw new RangeError(`KEEPER_AAVE_V3_CHAINS: no verified Aave v3 Pool for chain ${id.slice(0, 12)}`);
    const sb = String(env[`KEEPER_AAVE_V3_START_BLOCK_${chainId}`] ?? "").trim();
    const startBlock = sb === "" ? d.startBlock : /^\d{1,12}$/.test(sb) && BigInt(sb) >= d.startBlock ? BigInt(sb) : null;
    if (startBlock === null) throw new RangeError(`KEEPER_AAVE_V3_START_BLOCK_${chainId} must be a block >= ${d.startBlock}`);
    const urls = String(env[`KEEPER_AAVE_V3_RPC_URLS_${chainId}`] ?? "").split(",").map((s) => s.trim()).filter(Boolean);
    const base = { chainId, ...d, startBlock, file: path.join(stateDir, `aave_v3_borrowers_${chainId}.json`) };
    let rpc = null;
    try {
      rpc = urls.length ? rpcFactory(urls, chainId) : null;
    } catch (e) {
      return { ...base, rpc: null, refused: { status: e?.code ?? "RPC_PROVIDERS_INSUFFICIENT", error: errText(e, 160) } };
    }
    if (!rpc || !Array.isArray(rpc.providers) || rpc.providers.length < 2) {
      const n = Array.isArray(rpc?.providers) ? rpc.providers.length : 0;
      return { ...base, rpc: null, refused: { status: "RPC_PROVIDERS_INSUFFICIENT", error: `KEEPER_AAVE_V3_RPC_URLS_${chainId} must name >= 2 distinct providers (${n} configured)` } };
    }
    return { ...base, rpc, refused: null };
  });
  return {
    chains,
    maxHeadLagS: intEnv(env, "KEEPER_AAVE_V3_MAX_HEAD_LAG_S", 30, 1, 600),
    indexEveryMs: intEnv(env, "KEEPER_AAVE_V3_INDEX_EVERY_S", 60, 1, 86_400) * 1000,
    chunksPerRun: intEnv(env, "KEEPER_AAVE_V3_INDEX_CHUNKS_PER_RUN", 32, 1, 100_000),
    // the index cap evicts the borrowers seen least recently (whatever their debt), so it defaults to the limit; the
    // prune keeps it at the accounts that still owe. Past 9,344 the health scan takes ceil(n / 9,344) rounds.
    maxBorrowers: intEnv(env, "KEEPER_AAVE_V3_MAX_BORROWERS", 100_000, 1, 100_000),
  };
}

/**
 * The runner's per-cycle source: ({ nowMs }) -> { schema, liveBroadcastCapable: false, chains: [...] }. Never throws
 * for one chain's trouble (that chain reports its code and no candidates); chains run in parallel.
 */
export function createAaveV3DiscoverySource(cfg, { clock = () => performance.now(), sizer = createAaveV3Sizer({ clock }), exec = null } = {}) {
  // r3: no reorg state in memory (the anchor and the reconciling flag live in the index file); `reconcileNext` only
  // queues a reconciling run for evidence seen while another run was in flight (r4: that evidence is already on disk)
  const st = new Map(cfg.chains.map((c) => [c.chainId, { running: null, lastStartMs: null, last: null, reconcileNext: null }]));
  const kickIndex = (c, q, nowMs, now = false, reconcile = false) => {
    const s = st.get(c.chainId);
    if (s.running) {
      if (reconcile) s.reconcileNext = { q, nowMs };
      return;
    }
    if (!now && s.lastStartMs !== null && nowMs - s.lastStartMs < cfg.indexEveryMs) return;
    s.lastStartMs = nowMs;
    s.running = runBorrowerIndexer({
      rpc: c.rpc, file: c.file, chainId: c.chainId, morpho: c.pool, event: AAVE_V3_BORROW_EVENT,
      markets: [{ marketId: ALL_RESERVES_MARKET, startBlock: c.startBlock }],
      quorum: { providers: q.scanProviders, callMany: q.callMany, confirmPin: q.confirmPin, head: q.head.number, headHash: q.head.hash },
      reorgLookbackBlocks: reorgLookbackBlocksFor(c.blockTimeMs), maxChunksPerMarket: cfg.chunksPerRun,
      maxBorrowersPerMarket: cfg.maxBorrowers, pruneZeroBorrowShares: true, rewindBelowCursor: true, reconcile,
    }).then((r) => {
      const m = r.markets[ALL_RESERVES_MARKET];
      s.last = {
        status: m.status, error: m.error, lastIndexedBlock: m.lastIndexedBlock, complete: m.complete, borrowers: m.borrowers, newBorrowers: m.newBorrowers, pruned: m.pruned,
        reconciling: m.reconciling === true, ...(m.rewoundFrom !== undefined ? { rewoundFrom: m.rewoundFrom } : {}),
      };
    }, (e) => {
      s.last = { status: e?.code ?? "INDEX_ERROR", error: errText(e, 160) };
    }).finally(() => {
      s.running = null;
      const next = s.reconcileNext;
      s.reconcileNext = null;
      if (next) kickIndex(c, next.q, next.nowMs, true, true); // persist the evidence now, not on the next cycle
    });
  };
  const scanChain = async (c, nowMs) => {
    const s = c.refused ? null : st.get(c.chainId);
    const out = { chainId: c.chainId, pool: c.pool, status: "OK", error: null, candidates: [], index: s?.last ?? null, indexRunning: s ? s.running !== null : false };
    if (c.refused) return { ...out, ...c.refused }; // r2: this chain alone, no I/O
    let borrowers;
    let market;
    try {
      const index = loadBorrowerIndex(c.file, { chainId: c.chainId, morpho: c.pool });
      borrowers = borrowersForMarket(index, ALL_RESERVES_MARKET);
      market = index.markets.get(ALL_RESERVES_MARKET) ?? null;
    } catch (e) {
      return { ...out, status: "INDEX_ERROR", error: errText(e, 160) };
    }
    try {
      const t0 = clock();
      // concurrency MAX: every chunk of the health round and of the sizing round is in flight at once (one round each)
      const q = await openScanQuorum(c.rpc, { chainId: c.chainId, nowMs, maxHeadLagS: cfg.maxHeadLagS, concurrency: MAX_SCAN_CONCURRENCY });
      const t1 = clock();
      const pinned = { block: q.head.number, blockHash: q.head.hash };
      // r3: every refusal below is reorg evidence (or unknown ancestry): no candidates, and a reconciling index run
      // starts at once (not on the interval). r4: the evidence is persisted HERE, synchronously, before this scan
      // returns (an in-flight run would only queue the reconciling one, and a restart would lose the queue);
      // RECONCILING_INDEX passes persist = false (already on disk, and re-recording it would void the run under way)
      const refuse = (status, error, persist = true) => {
        let err = error;
        if (persist) {
          try {
            markReorgEvidence(c.file, { chainId: c.chainId, morpho: c.pool, marketId: ALL_RESERVES_MARKET });
          } catch (e) {
            err = `${error}; evidence not persisted: ${errText(e, 80)}`; // (still no candidates)
          }
        }
        kickIndex(c, q, nowMs, true, true);
        return { ...out, ...pinned, status, error: err };
      };
      const cursorBlock = market?.lastIndexedBlock ?? null;
      const anchor = market?.anchor ?? null;
      if (cursorBlock !== null && q.head.number < cursorBlock) return refuse("INDEX_AHEAD_OF_HEAD", `the agreed pin ${q.head.number} is below the index cursor ${cursorBlock}`);
      if (market?.reconciling) return refuse("RECONCILING_INDEX", `reorg evidence at the index cursor ${cursorBlock}: no candidates until an agreed re-read lands`, false);
      if (cursorBlock !== null && anchor === null) return refuse("CURSOR_UNANCHORED", `the index cursor ${cursorBlock} has no anchor hash: its ancestry is unproven`);
      if (anchor && q.head.number === anchor.block && q.head.hash !== anchor.hash) return refuse("REORG_BELOW_CURSOR", `block ${anchor.block} changed hash under the index anchor`);
      if (anchor && q.head.number < anchor.block) return refuse("REORG_BELOW_CURSOR", `the agreed pin ${q.head.number} is below the index anchor ${anchor.block}`);
      const [hs, oc] = await Promise.allSettled([
        scanAaveV3Health({ quorum: q, chainId: c.chainId, borrowers }),
        anchor && q.head.number > anchor.block ? cursorOnChain(q.scanProviders, anchor) : true,
      ]);
      if (oc.status === "rejected") throw oc.reason; // CURSOR_UNCONFIRMED: ancestry unproven, no run on this pin
      if (!oc.value) return refuse("REORG_BELOW_CURSOR", `block ${anchor.block} is not the index anchor's block on the scan providers' chain`);
      kickIndex(c, q, nowMs); // r4: an ordinary run only on a pin whose ancestry holds the anchor (whatever the health batch did)
      if (hs.status === "rejected") throw hs.reason;
      const h = hs.value;
      const t2 = clock();
      const sz = h.candidates.length ? await sizer({ quorum: q, chainId: c.chainId, deployment: c, candidates: h.candidates }) : null;
      const sized = sz ? h.candidates.map((x, i) => ({ ...x, sizing: sz.results[i] })) : h.candidates;
      // EXECUTE (W69 PR 3, aave_v3_liquidation_exec.mjs): quote + 2-provider simulation on the same quorum and pin
      const x = sz && exec ? await exec({ quorum: q, chainId: c.chainId, deployment: c, candidates: sized }) : null;
      const candidates = x ? sized.map((y, i) => ({ ...y, execution: x.results[i] })) : sized;
      return { ...out, ...h, candidates, providers: q.providers, timing: { headMs: t1 - t0, healthMs: t2 - t1, healthRounds: Math.ceil(Math.ceil(borrowers.length / MC3_ROWS_PER_CALL) / scanConcurrencyFor(borrowers.length)), ...(sz?.timing ?? {}), ...(x?.timing ?? {}) } };
    } catch (e) {
      return { ...out, status: e?.code ?? "SCAN_ERROR", error: errText(e, 160) };
    }
  };
  const source = async ({ nowMs }) => ({
    schema: AAVE_V3_SCAN_SCHEMA, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    chains: await Promise.all(cfg.chains.map((c) => scanChain(c, nowMs))),
  });
  source.indexing = async () => { // tests / shutdown: wait for the index (and any reconciling run queued behind it)
    while ([...st.values()].some((s) => s.running)) await Promise.all([...st.values()].map((s) => s.running));
  };
  return source;
}

/**
 * r2: true when >= 2 scan providers name `cursor.hash` for block `cursor.block` (each asked once, in parallel); false
 * when any of them names another hash (that block left the canonical chain: a reorg below the cursor). Fewer than 2
 * answers is CURSOR_UNCONFIRMED (no candidates: the cursor's ancestry is unproven, never assumed).
 */
export async function cursorOnChain(providers, cursor) {
  const got = await Promise.allSettled((providers ?? []).map(async (p) => {
    const b = await p.call("eth_getBlockByNumber", [toQuantity(cursor.block), false]);
    if (!b || typeof b !== "object" || typeof b.hash !== "string" || !/^0x[0-9a-fA-F]{64}$/.test(b.hash)) throw new SafetyError("RPC_MALFORMED", "cursor block has no hash");
    if (quantityToBig(b.number, "block.number") !== cursor.block) throw new SafetyError("RPC_MALFORMED", "cursor block number mismatch");
    return b.hash.toLowerCase();
  }));
  const hashes = got.filter((r) => r.status === "fulfilled").map((r) => r.value);
  if (hashes.some((h) => h !== cursor.hash)) return false;
  if (hashes.length < 2) throw new SafetyError("CURSOR_UNCONFIRMED", `${hashes.length} scan provider(s) confirmed the index cursor block ${cursor.block}, 2 required`);
  return true;
}

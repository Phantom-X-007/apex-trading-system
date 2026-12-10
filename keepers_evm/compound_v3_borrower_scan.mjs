/**
 * APEX W69 (Lane B) — Compound v3 (Comet) borrower discovery + 2-provider health scan on Ethereum (1), Base (8453) and
 * Arbitrum (42161). READ-ONLY: nothing here reads a key, signs or sends (LIVE_BROADCAST_CAPABLE = false).
 *
 * Comet source cited at compound-finance/comet @ f766f515 (contracts/CometWithExtendedAssetList.sol "CWEAL",
 * contracts/CometMainInterface.sol "CMI"). A Comet account borrows when its base principal goes negative:
 *   withdrawBase (CWEAL:976-1004) emits Withdraw(src indexed, to indexed, amount) (CMI:39, CWEAL:998): borrower = src
 *   supplyBase (CWEAL:754-776) emits Supply(from indexed, dst indexed, amount) (CMI:37, CWEAL:771): dst (a repayment)
 *   absorbInternal (CWEAL:1056-1112) emits AbsorbDebt(absorber indexed, borrower indexed, ...) (CMI:46, CWEAL:1107)
 * Discovery reuses the W69 durable borrower index (evm_hidden_edges_bot/morpho_borrower_indexer.mjs) with this event
 * profile (`shapes`: one eth_getLogs, a topic0 OR-list of the three, borrower = topic1 / topic2 / topic2), one index
 * file per Comet, each range read on >= 2 distinct providers that must agree and confirm the pin (quorumBorrowLogs),
 * durable cursor, reorg re-read; a borrower whose pinned, quorum-agreed borrowBalanceOf (CWEAL:1233) is 0 is pruned.
 * Residual (documented, not guessed): transferBase (CWEAL:866-901) can open a borrow with no Withdraw / Supply event
 * (it emits Transfer(src, 0, ...) only when src had a supply). Such an account is found once it emits any of the three.
 *
 * Per cycle, per chain (state transitions):
 *   CONFIG   (r2) a chain whose provider list (KEEPER_COMPOUND_V3_RPC_URLS_<id>, else KEEPER_AAVE_V3_RPC_URLS_<id>) names
 *            < 2 distinct providers (or a URL its client refuses) is refused ALONE: RPC_PROVIDERS_INSUFFICIENT (or the
 *            client's code) every cycle, no I/O, no candidates; the other chains and the rest of the keeper run
 *   LOAD     the stored borrowers and index cursor of every Comet (local files; a corrupt / foreign / symlinked file ->
 *            INDEX_ERROR)
 *   PIN      openScanQuorum: every provider's head in ONE parallel round; < 2 fresh answers, a stale or future head, a
 *            hash disagreement or a stale pin -> that code, no candidates (fail closed for the whole chain)
 *   CURSOR   (r2, r3: the Aave scan's checks (#830 r3), over every Comet) each Comet's index file stores, in the same
 *            atomic save as its cursor, its anchor: the agreed pin { block, hash } its committed range was confirmed on.
 *            Checked in order over all Comets, each -> no candidates on the chain and a reconciling index run at once:
 *              pin below a cursor                                       -> INDEX_AHEAD_OF_HEAD
 *              a file says `reconciling` (reorg evidence persisted)     -> RECONCILING_INDEX
 *              a cursor with no anchor (unknown ancestry, pre-r3 file)  -> CURSOR_UNANCHORED
 *              pin at an anchor's height with another hash, or below an anchor, or past it while the scan providers
 *              name another hash for the anchor block (one eth_getBlockByNumber per provider per distinct anchor, in
 *              the same round as the health batch)                       -> REORG_BELOW_CURSOR
 *            r4 (#830 r4's fix): the refusal itself persists the evidence into every indexed Comet's file
 *            (markReorgEvidence, synchronous atomic saves) BEFORE the scan returns, whatever pass is in flight or
 *            queued; that pass never writes a flag back off, and a pass pinned before newer evidence clears no Comet,
 *            even one it reaches only after it (every run of a pass shares the pass's evidence sequence).
 *            RECONCILING_INDEX (already on disk) records nothing.
 *            A reconciling run (indexer `reconcile`) first saves `reconciling: true` into each indexed Comet's file,
 *            then re-reads its reorg window (rewinding through the lookback when the pin is below the cursor); only a
 *            chunk agreed by >= 2 providers confirming the pin's hash clears it, in the save that moves cursor and
 *            anchor. A failed, short or interrupted re-read (DISCOVERY_BEHIND, RANGE_LIMIT_AT_FLOOR, a crash, a
 *            restart) leaves it set: candidates return only after an agreed re-read past the fork point
 *   HEALTH   ONE pinned callMany: per Comet baseToken() (must equal the verified one, else COMET_WIRING_CHANGED for that
 *            Comet), baseTokenPriceFeed(), numAssets() and getAssetInfo(0..23) (MAX_ASSETS_FOR_ASSET_LIST, CWEAL:109; i >= numAssets reverts
 *            BadAsset, AssetList.sol:175); per borrower isLiquidatable (CWEAL:418) + borrowBalanceOf. Any row that
 *            differs between providers -> SCAN_STATE_MISMATCH, no candidates. A row that reverted or does not decode is
 *            `unreadable`, never a candidate; isLiquidatable true with borrowBalanceOf 0 is `inconsistent`, never one.
 *   COLLATERAL only when there are candidates: ONE more pinned callMany of userCollateral(account, asset) (CometStorage
 *            :72) for every asset of the candidate's Comet (every row agreed by >= 2 providers, else that code)
 *   INDEX    in the background (never awaited by the cycle, at most one run in flight per chain, at most one start per
 *            INDEX_EVERY_MS; r4: an ordinary run starts only once the pin's ancestry holds every anchor): each Comet's
 *            log index advanced to the same pin, zero-debt borrowers pruned.
 * Latency: 2 parallel rounds per provider when nothing is liquidatable (head, health), 3 with candidates; the log index
 * never sits on the cycle's path. Output: candidates (a disarmed target list with no livePlan: the keeper runner records
 * them in keeper_status.json only). Failure modes: provider down / lying / lagging -> no candidates this cycle; crash
 * mid-index -> the file holds the last agreed range; index behind head (backfill) -> known borrowers only.
 * Memory (r2): every RPC reply is stream-read under COMPOUND_V3_MAX_RPC_RESPONSE_BYTES (the Aave scan's capped client,
 * aaveV3Rpc); a larger Withdraw / Supply / AbsorbDebt log reply is refused (RPC_RESPONSE_TOO_LARGE) and its range halved
 * down to the indexer's floor (RANGE_LIMIT_AT_FLOOR, cursor unchanged), so transient memory is bounded by the cap x
 * in-flight replies, never by the reply size. Restart (r3, r4): every anchor and reconciling flag is on disk, written
 * before the refusing scan returns, so a fresh process applies the same refusals before its first index run lands;
 * nothing reorg-related lives only in memory.
 */
import path from "node:path";

import {
  borrowersForMarket, loadBorrowerIndex, markReorgEvidence, reorgEvidenceSeqNow, reorgLookbackBlocksFor, runBorrowerIndexer,
} from "../evm_hidden_edges_bot/morpho_borrower_indexer.mjs";
import { SafetyError, defineFn, errText, eventTopic, openScanQuorum } from "../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { AAVE_V3_MAX_RPC_RESPONSE_BYTES, aaveV3Rpc, cursorOnChain } from "./aave_v3_borrower_scan.mjs";

export const COMPOUND_V3_SCAN_SCHEMA = "apex.keepers_evm.compound_v3_borrower_scan.v1";
export const LIVE_BROADCAST_CAPABLE = false;

/**
 * Every Comet on these chains. Sources (checked 2026-12-09): compound-finance/comet @ f766f515
 * deployments/{mainnet,base,arbitrum}/<market>/roots.json `comet`; on chain, two public providers per chain answered
 * the same baseToken(), numAssets() and every getAssetInfo(i) at one block (the base token is stored here and re-checked
 * every cycle). startBlock = first block with code at the Comet proxy (eth_getCode bisection on one archive provider,
 * then code at startBlock and none at startBlock - 1 confirmed on a second one). No Comet event predates its proxy.
 */
const m = (comet, baseToken, startBlock) => Object.freeze({ comet, baseToken, startBlock });
export const COMPOUND_V3_DEPLOYMENTS = Object.freeze({
  1: Object.freeze({
    blockTimeMs: 12_000n,
    markets: Object.freeze({
      usdc: m("0xc3d688b66703497daa19211eedff47f25384cdc3", "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", 15_331_586n),
      weth: m("0xa17581a9e3356d9a858b789d68b4d866e593ae94", "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2", 16_400_710n),
      usdt: m("0x3afdc9bca9213a35503b077a6072f3d0d5ab0840", "0xdac17f958d2ee523a2206206994597c13d831ec7", 20_190_637n),
      wsteth: m("0x3d0bb1ccab520a66e607822fc55bc921738fafe3", "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0", 20_683_535n),
      usds: m("0x5d409e56d886231adaf00c8775665ad0f9897b56", "0xdc035d45d973e3ec169d2276ddab16f1e407384f", 20_987_551n),
      wbtc: m("0xe85dc543813b8c2cfeaac371517b925a166a9293", "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599", 21_820_087n),
    }),
  }),
  8453: Object.freeze({
    blockTimeMs: 2_000n,
    markets: Object.freeze({
      usdbc: m("0x9c4ec768c28520b50860ea7a15bd7213a9ff58bf", "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca", 2_197_588n),
      weth: m("0x46e6b214b524310239732d51387075e0e70970bf", "0x4200000000000000000000000000000000000006", 2_495_303n),
      usdc: m("0xb125e6687d4313864e53df431d5425969c15eb2f", "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", 11_699_480n),
      aero: m("0x784efeb622244d2348d4f2522f8860b96fbece89", "0x940181a94a35a4569e4529a3cdfb74e38fd98631", 20_852_405n),
      usds: m("0x2c776041ccfe903071af44aa147368a9c8eea518", "0x820c137fa70c8691f0e44dc420a5e53c168921dc", 26_046_502n),
    }),
  }),
  42161: Object.freeze({
    blockTimeMs: 250n,
    markets: Object.freeze({
      "usdc.e": m("0xa5edbdd9646f8dff606d7448e414884c7d905dca", "0xff970a61a04b1ca14834a43f5de4533ebddb5cc8", 87_335_214n),
      usdc: m("0x9c4ec768c28520b50860ea7a15bd7213a9ff58bf", "0xaf88d065e77c8cc2239327c5edb3a432268e5831", 122_080_500n),
      weth: m("0x6f7d514bbd4aff3bcd1140b7344b32f063dee486", "0x82af49447d8a07e3bd95bd0d56f35241523fbab1", 219_386_101n),
      usdt: m("0xd98be00b5d27fc98112bde293e487f8d4ca57d07", "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9", 223_796_350n),
    }),
  }),
});

export const COMET_TOPICS = Object.freeze({
  Withdraw: eventTopic("Withdraw(address,address,uint256)"),
  Supply: eventTopic("Supply(address,address,uint256)"),
  AbsorbDebt: eventTopic("AbsorbDebt(address,address,uint256,uint256)"),
});
export const FN = Object.freeze({
  isLiquidatable: defineFn("isLiquidatable(address)", ["address"], ["bool"]),
  borrowBalanceOf: defineFn("borrowBalanceOf(address)", ["address"], ["uint256"]),
  baseToken: defineFn("baseToken()", [], ["address"]),
  baseTokenPriceFeed: defineFn("baseTokenPriceFeed()", [], ["address"]),
  numAssets: defineFn("numAssets()", [], ["uint8"]),
  // CometCore.AssetInfo is all-static: offset, asset, priceFeed, scale, borrowCF, liquidateCF, liquidationFactor, supplyCap
  getAssetInfo: defineFn("getAssetInfo(uint8)", ["uint8"], ["uint8", "address", "address", "uint64", "uint64", "uint64", "uint64", "uint128"]),
  userCollateral: defineFn("userCollateral(address,address)", ["address", "address"], ["uint128", "uint128"]),
});
/** One index entry per Comet (every account): the event names no market. */
export const ALL_ACCOUNTS_MARKET = `0x${"00".repeat(32)}`;
export const COMET_EVENT = Object.freeze({
  byMarket: false,
  shapes: Object.freeze([
    Object.freeze({ topic0: COMET_TOPICS.Withdraw, topicCount: 3, borrowerTopic: 1 }),
    Object.freeze({ topic0: COMET_TOPICS.Supply, topicCount: 3, borrowerTopic: 2 }),
    Object.freeze({ topic0: COMET_TOPICS.AbsorbDebt, topicCount: 3, borrowerTopic: 2 }),
  ]),
  positionFn: FN.borrowBalanceOf, positionArgs: (_id, a) => [a], debtOf: (v) => v[0],
});
export const MAX_COMET_ASSETS = 24;
export const MAX_SCAN_CONCURRENCY = 64;
export const MAX_CANDIDATES = 64;
export const MAX_HEAD_LAG_S = 30;
export const INDEX_EVERY_MS = 60_000;
export const MAX_BORROWERS_PER_COMET = 100_000;
/** r2: the Aave scan's per-reply byte cap and client (shared, not copied). A health chunk is ~150 rows; 2 MiB holds
 * ~6,000 Comet logs, far above a 500-block (indexer floor) range of one Comet on every listed chain. */
export const COMPOUND_V3_MAX_RPC_RESPONSE_BYTES = AAVE_V3_MAX_RPC_RESPONSE_BYTES;
export const compoundV3Rpc = aaveV3Rpc;

export function compoundV3Deployment(chainId) {
  const d = COMPOUND_V3_DEPLOYMENTS[chainId];
  if (!d) throw new SafetyError("CHAIN_UNSUPPORTED", `no verified Comet for chain ${String(chainId).slice(0, 12)}`);
  return d;
}

/** Health round rows -> per-Comet status and candidates (exact; no row is ever guessed). */
function classify(markets, borrowersOf, rows) {
  let k = 0;
  const out = [];
  const candidates = [];
  for (const mk of markets) {
    const base = rows[k++];
    const feed = rows[k++];
    const num = rows[k++];
    const infos = rows.slice(k, k + MAX_COMET_ASSETS);
    k += MAX_COMET_ASSETS;
    const who = borrowersOf(mk);
    const health = rows.slice(k, k + 2 * who.length);
    k += 2 * who.length;
    const n = num.ok ? Number(num.value[0]) : -1;
    const assets = n >= 0 && n <= MAX_COMET_ASSETS && infos.slice(0, n).every((r) => r.ok)
      ? infos.slice(0, n).map((r) => ({ offset: r.value[0], asset: r.value[1], priceFeed: r.value[2], scale: r.value[3], liquidationFactor: r.value[6] }))
      : null;
    const st = { market: mk.name, comet: mk.comet, status: "OK", scanned: who.length, unreadable: 0, inconsistent: 0, liquidatableCount: 0 };
    if (!base.ok || base.value[0] !== mk.baseToken) {
      out.push({ ...st, status: "COMET_WIRING_CHANGED" });
      continue;
    }
    if (!assets || !feed.ok) {
      out.push({ ...st, status: "ASSET_LIST_UNREADABLE" });
      continue;
    }
    for (let i = 0; i < who.length; i++) {
      const [liq, debt] = [health[2 * i], health[2 * i + 1]];
      if (!liq.ok || !debt.ok) st.unreadable += 1;
      else if (liq.value[0] === true && debt.value[0] === 0n) st.inconsistent += 1;
      else if (liq.value[0] === true) {
        st.liquidatableCount += 1;
        candidates.push({ market: mk.name, comet: mk.comet, baseToken: mk.baseToken, borrower: who[i], borrowBalance: debt.value[0], assets, baseFeed: feed.value[0] });
      }
    }
    out.push(st);
  }
  return { markets: out, candidates };
}

/**
 * Health of every indexed borrower of `markets` ([{ name, comet, baseToken }]) through `quorum` (an openScanQuorum of
 * this chain): one pinned callMany, then one more for the candidates' collateral. Throws the quorum's code on any
 * disagreement or unattested batch. Candidates: at most MAX_CANDIDATES per chain, each with its non-zero collateral
 * balances (`collateral`: [{ asset, balance }]).
 */
export async function scanCompoundV3Health({ quorum, markets, borrowers }) {
  const borrowersOf = (mk) => borrowers.get(mk.comet) ?? [];
  const items = markets.flatMap((mk) => [
    { target: mk.comet, fn: FN.baseToken }, { target: mk.comet, fn: FN.baseTokenPriceFeed }, { target: mk.comet, fn: FN.numAssets },
    ...Array.from({ length: MAX_COMET_ASSETS }, (_, i) => ({ target: mk.comet, fn: FN.getAssetInfo, args: [BigInt(i)] })),
    ...borrowersOf(mk).flatMap((a) => [{ target: mk.comet, fn: FN.isLiquidatable, args: [a] }, { target: mk.comet, fn: FN.borrowBalanceOf, args: [a] }]),
  ]);
  const rows = await quorum.callMany(items);
  if (rows.length !== items.length) throw new SafetyError("MULTICALL_LENGTH_MISMATCH", "health rows do not match the request");
  const { markets: status, candidates: all } = classify(markets, borrowersOf, rows);
  // each Comet's largest borrowBalance first (address on ties), then round-robin over the Comets in deployment order:
  // base units of two Comets (USDC 6 decimals, WETH 18) are never compared
  const per = markets.map((mk) => all.filter((c) => c.comet === mk.comet)
    .sort((a, b) => (a.borrowBalance !== b.borrowBalance ? (a.borrowBalance > b.borrowBalance ? -1 : 1) : a.borrower < b.borrower ? -1 : 1)));
  const ranked = [];
  for (let r = 0; ranked.length < all.length; r++) for (const list of per) if (list[r]) ranked.push(list[r]);
  const top = ranked.slice(0, MAX_CANDIDATES);
  let collateralRounds = 0;
  if (top.length) {
    const req = top.flatMap((c) => c.assets.map((x) => ({ target: c.comet, fn: FN.userCollateral, args: [c.borrower, x.asset] })));
    const col = await quorum.callMany(req);
    if (col.length !== req.length) throw new SafetyError("MULTICALL_LENGTH_MISMATCH", "collateral rows do not match the request");
    collateralRounds = 1;
    let k = 0;
    for (const c of top) {
      const r = col.slice(k, k + c.assets.length);
      k += c.assets.length;
      c.collateralReadable = r.every((x) => x.ok);
      c.collateral = c.collateralReadable ? c.assets.map((x, i) => ({ asset: x.asset, balance: r[i].value[0] })).filter((x) => x.balance > 0n) : [];
    }
  }
  // asset infos and the base price feed stay with the candidate for the execution planner, out of keeper_status.json
  const candidates = top.map(({ assets, baseFeed, ...c }) => Object.defineProperties(c, { assets: { value: assets }, baseFeed: { value: baseFeed } }));
  return {
    block: quorum.head.number, blockHash: quorum.head.hash, markets: status,
    scanned: status.reduce((s, x) => s + x.scanned, 0), liquidatableCount: all.length, collateralRounds, candidates,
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
 * Env -> config, or null when KEEPER_COMPOUND_V3_DISCOVERY is not "1" (default 0: nothing is built or read). Each chain
 * in KEEPER_COMPOUND_V3_CHAINS (default 1,8453,42161) reads KEEPER_COMPOUND_V3_RPC_URLS_<chainId>, else the Aave scan's
 * KEEPER_AAVE_V3_RPC_URLS_<chainId>, which should name >= 2 distinct providers (registrable domains). r2: a chain
 * without them (or with a URL its client refuses) is refused alone: its entry carries `refused`
 * (RPC_PROVIDERS_INSUFFICIENT, or the client's code) and no rpc, and reports that status every cycle with no I/O, while
 * the other chains scan. A malformed flag, chain list, start block or chunk count is still a RangeError (main exits 2
 * before any I/O): those are typos in static config, not one chain's providers. KEEPER_COMPOUND_V3_START_BLOCK_<chainId>
 * only moves each Comet's backfill start LATER (max(creation block, value): older borrowers are then missed, by the
 * operator's choice).
 */
export function compoundV3DiscoveryConfig(env = {}, { stateDir, rpcFactory = compoundV3Rpc } = {}) {
  if (!flag01(env, "KEEPER_COMPOUND_V3_DISCOVERY")) return null;
  const ids = String(env.KEEPER_COMPOUND_V3_CHAINS ?? "1,8453,42161").split(",").map((s) => s.trim()).filter(Boolean);
  if (!ids.length || new Set(ids).size !== ids.length) throw new RangeError("KEEPER_COMPOUND_V3_CHAINS must list distinct chain ids");
  const chains = ids.map((id) => {
    const chainId = Number(id);
    const d = COMPOUND_V3_DEPLOYMENTS[chainId];
    if (!/^\d+$/.test(id) || !d) throw new RangeError(`KEEPER_COMPOUND_V3_CHAINS: no verified Comet for chain ${id.slice(0, 12)}`);
    const sb = String(env[`KEEPER_COMPOUND_V3_START_BLOCK_${chainId}`] ?? "").trim();
    if (sb !== "" && !/^\d{1,12}$/.test(sb)) throw new RangeError(`KEEPER_COMPOUND_V3_START_BLOCK_${chainId} must be a block number`);
    const floor = sb === "" ? 0n : BigInt(sb);
    const markets = Object.entries(d.markets).map(([name, mk]) => ({
      name, ...mk, startBlock: mk.startBlock > floor ? mk.startBlock : floor,
      file: path.join(stateDir, `compound_v3_borrowers_${chainId}_${mk.comet}.json`),
    }));
    const base = { chainId, blockTimeMs: d.blockTimeMs, markets };
    const raw = String(env[`KEEPER_COMPOUND_V3_RPC_URLS_${chainId}`] ?? "").trim() || String(env[`KEEPER_AAVE_V3_RPC_URLS_${chainId}`] ?? "").trim();
    const urls = raw.split(",").map((s) => s.trim()).filter(Boolean);
    let rpc = null;
    try {
      rpc = urls.length ? rpcFactory(urls, chainId) : null;
    } catch (e) {
      return { ...base, rpc: null, refused: { status: e?.code ?? "RPC_PROVIDERS_INSUFFICIENT", error: errText(e, 160) } };
    }
    if (!rpc || !Array.isArray(rpc.providers) || rpc.providers.length < 2) {
      const n = Array.isArray(rpc?.providers) ? rpc.providers.length : 0;
      return {
        ...base, rpc: null,
        refused: { status: "RPC_PROVIDERS_INSUFFICIENT", error: `KEEPER_COMPOUND_V3_RPC_URLS_${chainId} (or KEEPER_AAVE_V3_RPC_URLS_${chainId}) must name >= 2 distinct providers (${n} configured)` },
      };
    }
    return { ...base, rpc, refused: null };
  });
  return { chains, indexEveryMs: INDEX_EVERY_MS, chunksPerRun: intEnv(env, "KEEPER_COMPOUND_V3_INDEX_CHUNKS_PER_RUN", 32, 1, 100_000) };
}

/**
 * The runner's per-cycle source: ({ nowMs }) -> { schema, liveBroadcastCapable: false, chains: [...] }. Never throws
 * for one chain's trouble (that chain reports its code and no candidates); chains run in parallel. `exec` (PR 2,
 * compound_v3_liquidation_exec.mjs) plans the candidates on the same quorum and pin: `candidate.execution`.
 */
export function createCompoundV3DiscoverySource(cfg, { clock = () => performance.now(), exec = null } = {}) {
  // r3 (#830 r3's fix, per Comet): no reorg state in memory (each Comet's anchor and reconciling flag live in its index
  // file); `reconcileNext` only queues a reconciling run for evidence seen while another run was in flight (r4: that
  // evidence is already on disk)
  const st = new Map(cfg.chains.map((c) => [c.chainId, { running: null, lastStartMs: null, last: null, reconcileNext: null }]));
  const kickIndex = (c, q, nowMs, now = false, reconcile = false) => {
    const s = st.get(c.chainId);
    if (s.running) {
      if (reconcile) s.reconcileNext = { q, nowMs };
      return;
    }
    if (!now && s.lastStartMs !== null && nowMs - s.lastStartMs < cfg.indexEveryMs) return;
    s.lastStartMs = nowMs;
    const evidenceSeq = reorgEvidenceSeqNow(); // r4: one sequence for the whole pass (every Comet's run, in turn)
    s.running = (async () => {
      const last = {};
      for (const mk of c.markets) { // one Comet after another: a chain's index never holds more than one log range in flight
        try {
          // reorg evidence is about the chain, not one Comet: a reconciling run flags (and re-reads) every indexed Comet
          const r = await runBorrowerIndexer({
            rpc: c.rpc, file: mk.file, chainId: c.chainId, morpho: mk.comet, event: COMET_EVENT,
            markets: [{ marketId: ALL_ACCOUNTS_MARKET, startBlock: mk.startBlock }],
            quorum: { providers: q.scanProviders, callMany: q.callMany, confirmPin: q.confirmPin, head: q.head.number, headHash: q.head.hash },
            reorgLookbackBlocks: reorgLookbackBlocksFor(c.blockTimeMs), maxChunksPerMarket: cfg.chunksPerRun,
            maxBorrowersPerMarket: MAX_BORROWERS_PER_COMET, pruneZeroBorrowShares: true, rewindBelowCursor: true, reconcile, evidenceSeq,
          });
          const x = r.markets[ALL_ACCOUNTS_MARKET];
          last[mk.name] = {
            status: x.status, error: x.error, lastIndexedBlock: x.lastIndexedBlock, complete: x.complete, borrowers: x.borrowers, newBorrowers: x.newBorrowers, pruned: x.pruned,
            reconciling: x.reconciling === true, ...(x.rewoundFrom !== undefined ? { rewoundFrom: x.rewoundFrom } : {}),
          };
        } catch (e) {
          last[mk.name] = { status: e?.code ?? "INDEX_ERROR", error: errText(e, 160) };
        }
      }
      s.last = last;
    })().finally(() => {
      s.running = null;
      const next = s.reconcileNext;
      s.reconcileNext = null;
      if (next) kickIndex(c, next.q, next.nowMs, true, true); // persist the evidence now, not on the next cycle
    });
  };
  const scanChain = async (c, nowMs) => {
    const s = c.refused ? null : st.get(c.chainId);
    const out = { chainId: c.chainId, status: "OK", error: null, candidates: [], index: s?.last ?? null, indexRunning: s ? s.running !== null : false };
    if (c.refused) return { ...out, ...c.refused }; // r2: this chain alone, no I/O
    const borrowers = new Map();
    const stored = []; // [{ mk, cursor, anchor, reconciling }]: each Comet's durable cursor and r3 anchor / flag
    try {
      for (const mk of c.markets) {
        const index = loadBorrowerIndex(mk.file, { chainId: c.chainId, morpho: mk.comet });
        borrowers.set(mk.comet, borrowersForMarket(index, ALL_ACCOUNTS_MARKET));
        const m = index.markets.get(ALL_ACCOUNTS_MARKET) ?? null;
        stored.push({ mk, cursor: m?.lastIndexedBlock ?? null, anchor: m?.anchor ?? null, reconciling: m?.reconciling === true });
      }
    } catch (e) {
      return { ...out, status: "INDEX_ERROR", error: errText(e, 160) };
    }
    try {
      const t0 = clock();
      const q = await openScanQuorum(c.rpc, { chainId: c.chainId, nowMs, maxHeadLagS: MAX_HEAD_LAG_S, concurrency: MAX_SCAN_CONCURRENCY });
      const t1 = clock();
      const pinned = { block: q.head.number, blockHash: q.head.hash };
      // r3: the Aave scan's refusals (#830 r3), in its order, over every Comet of the chain. Each is reorg evidence (or
      // unknown ancestry): no candidates on the chain, and a reconciling index run starts at once (not on the interval),
      // which first persists `reconciling` into each indexed Comet's file. r4: the evidence is persisted HERE, into
      // every Comet's file, synchronously, before this scan returns (an in-flight pass would only queue the
      // reconciling one, and a restart would lose the queue); RECONCILING_INDEX passes persist = false (already on
      // disk, and re-recording it would void the pass under way)
      const refuse = (status, error, persist = true) => {
        const failed = [];
        if (persist) {
          for (const { mk } of stored) {
            try {
              markReorgEvidence(mk.file, { chainId: c.chainId, morpho: mk.comet, marketId: ALL_ACCOUNTS_MARKET });
            } catch (e) {
              failed.push(`${mk.name}: ${errText(e, 60)}`);
            }
          }
        }
        kickIndex(c, q, nowMs, true, true);
        return { ...out, ...pinned, status, error: failed.length ? `${error}; evidence not persisted (${failed.join("; ")})` : error };
      };
      const head = q.head.number;
      const ahead = stored.find((x) => x.cursor !== null && head < x.cursor);
      if (ahead) return refuse("INDEX_AHEAD_OF_HEAD", `the agreed pin ${head} is below the ${ahead.mk.name} Comet's index cursor ${ahead.cursor}`);
      const pending = stored.find((x) => x.reconciling);
      if (pending) return refuse("RECONCILING_INDEX", `reorg evidence at the ${pending.mk.name} Comet's index cursor ${pending.cursor}: no candidates until an agreed re-read lands`, false);
      const loose = stored.find((x) => x.cursor !== null && x.anchor === null);
      if (loose) return refuse("CURSOR_UNANCHORED", `the ${loose.mk.name} Comet's index cursor ${loose.cursor} has no anchor hash: its ancestry is unproven`);
      const forked = stored.find((x) => x.anchor && head === x.anchor.block && q.head.hash !== x.anchor.hash);
      if (forked) return refuse("REORG_BELOW_CURSOR", `block ${forked.anchor.block} changed hash under the ${forked.mk.name} Comet's index anchor`);
      const behind = stored.find((x) => x.anchor && head < x.anchor.block);
      if (behind) return refuse("REORG_BELOW_CURSOR", `the agreed pin ${head} is below the ${behind.mk.name} Comet's index anchor ${behind.anchor.block}`);
      // the anchors behind the pin, one ancestry read per distinct { block, hash } (Comets indexed together share one)
      const past = [...new Map(stored.filter((x) => x.anchor && head > x.anchor.block).map(({ anchor: k }) => [`${k.block}:${k.hash}`, k])).values()];
      const [hs, oc] = await Promise.allSettled([
        scanCompoundV3Health({ quorum: q, markets: c.markets, borrowers }),
        Promise.all(past.map(async (k) => ((await cursorOnChain(q.scanProviders, k)) ? null : k))),
      ]);
      if (oc.status === "rejected") throw oc.reason; // CURSOR_UNCONFIRMED: ancestry unproven, no run on this pin
      const gone = oc.value.find((k) => k !== null);
      if (gone) return refuse("REORG_BELOW_CURSOR", `block ${gone.block} is not an index anchor's block on the scan providers' chain`);
      kickIndex(c, q, nowMs); // r4: an ordinary run only on a pin whose ancestry holds every anchor (whatever the health batch did)
      if (hs.status === "rejected") throw hs.reason;
      const h = hs.value;
      const t2 = clock();
      // EXECUTE (PR 2): only after the CURSOR check passed, on the same quorum and pin
      const x = exec && h.candidates.length ? await exec({ quorum: q, chainId: c.chainId, candidates: h.candidates }) : null;
      if (x) h.candidates.forEach((y, i) => (y.execution = x.results[i]));
      return { ...out, ...h, providers: q.providers, timing: { headMs: t1 - t0, healthMs: t2 - t1, healthRounds: 1 + h.collateralRounds, ...(x?.timing ?? {}) } };
    } catch (e) {
      return { ...out, status: e?.code ?? "SCAN_ERROR", error: errText(e, 160) };
    }
  };
  const source = async ({ nowMs }) => ({
    schema: COMPOUND_V3_SCAN_SCHEMA, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    chains: await Promise.all(cfg.chains.map((c) => scanChain(c, nowMs))),
  });
  source.indexing = async () => { // tests / shutdown: wait for the index (and any reconciling run queued behind it)
    while ([...st.values()].some((s) => s.running)) await Promise.all([...st.values()].map((s) => s.running));
  };
  return source;
}

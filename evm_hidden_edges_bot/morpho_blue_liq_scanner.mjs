/**
 * APEX W69 — Morpho Blue standard-liquidation discovery + sizing on Base (8453) and Ethereum (1). READ-ONLY: nothing
 * here signs or sends, and its candidates reach keeper_status.json (never alerts). Only a SIMULATED_READY execution's
 * non-enumerable livePlan reaches live.execute, and only in an armed session (HIDDEN_EDGES_LIVE_ARMED=1, default 0).
 *
 * Singleton: 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb on both chains, per Morpho's official address list
 * (docs.morpho.org/get-started/resources/addresses, read 2026-12-09). Checked on-chain 2026-12-09: eth_getCode at
 * latest is the same 15,623-byte runtime on two providers per chain (Ethereum: ethereum-rpc.publicnode.com, eth.drpc.org;
 * Base: base-rpc.publicnode.com, mainnet.base.org, base.drpc.org); code exists at deployBlock and is empty at
 * deployBlock - 1 (Ethereum 18883124: eth.drpc.org, rpc.flashbots.net, eth-mainnet.public.blastapi.io;
 * Base 13977148: mainnet.base.org, base.drpc.org).
 *
 * Per chain and cycle (state is caller-owned and lives for the process):
 *   1. pin    openScanQuorum: >= 2 distinct providers agree on a block hash (stale / future head, fewer than 2: ERROR).
 *   2. find   CreateMarket logs [cursor + 1 - reorg lookback, pin], <= maxDiscoveryChunks chunks, each through
 *             quorumBorrowLogs (>= 2 providers, each re-confirming the pin after its logs). A log's id must equal
 *             keccak256(abi.encode(marketParams)) or it is RPC_MALFORMED. Disagreement: cursor stays, range re-read.
 *             The cursor and market list are durable (morpho_blue_markets_<chainId>.json; corrupt: MARKETS_CORRUPT).
 *             A pin behind the saved cursor reads and writes nothing (MARKETS_PIN_BEHIND_CURSOR, DEGRADED); a list the
 *             loader would reject is never written (MARKETS_SELF_CHECK_FAILED). r3: the writer's check IS the loader
 *             (marketListFromBytes on the exact bytes to be renamed in); a list over MARKETS_FILE_MAX_BYTES is bounded
 *             (marketKeepOrder) and the chain stays DEGRADED with MARKETS_FILE_TOO_LARGE (see persistMarketList).
 *   3. index  runBorrowerIndexer (durable 2-provider Borrow-log index, one file per chain) over the selected markets:
 *             those whose previous pinned read showed totalBorrowAssets > 0, ranked by USD borrow (pinned oracle
 *             usdPx, see USD_STABLES), at most maxMarkets. Each market's startBlock is its CreateMarket block.
 *   4. health ONE pinned q.callMany (one parallel Multicall3 round per provider): market() of every known market,
 *             idToMarketParams + oracle price() of selected markets, decimals() of uncached loan tokens, the USD
 *             reference oracles, position() of every indexed borrower. Any row two providers answer differently:
 *             SCAN_STATE_MISMATCH, chain ERROR.
 *   5. plan   per selected market fail closed on NOT_CREATED, PARAMS_MISMATCH (pinned params != the log's), ORACLE_REVERTED,
 *             ORACLE_ZERO; per borrower exact Morpho math below; liquidatable rows are sized as liquidate() would and
 *             ranked by USD incentive; the top ones get an execution plan (morpho_blue_liq_exec.mjs, same quorum).
 *
 * Math (morpho-blue src/Morpho.sol, SharesMathLib VIRTUAL_SHARES 1e6 / VIRTUAL_ASSETS 1, ConstantsLib):
 *   borrowed  = toAssetsUp(borrowShares);   maxBorrow = wMulDown(mulDivDown(collateral, price, 1e36), lltv)
 *   liquidatable <=> borrowShares > 0 && maxBorrow < borrowed            (_isHealthy: healthy iff maxBorrow >= borrowed)
 *   LIF = min(1.15e18, wDivDown(WAD, WAD - wMulDown(0.3e18, WAD - lltv)))  (flashloan_optimal_sizer, same rounding)
 *   repay all shares: seized = mulDivDown(wMulDown(toAssetsDown(borrowShares), LIF), 1e36, price), if <= collateral
 *   else seize all collateral: repaidShares = toSharesUp(wDivUp(mulDivUp(collateral, price, 1e36), LIF))
 * Status (r2): OK = discovery and every selected market's index complete through the pin; BACKFILL_IN_PROGRESS = a chunk
 *   budget (discovery or index) ran out or a newly borrowing market waits for its first index run (summary.coverage
 *   has the blocks left; candidates found are real, the list is not exhaustive); DEGRADED = any failure, and a selected
 *   market whose index run is not OK this cycle (e.g. providers disagree on a Borrow-log window) is INDEX_INCOMPLETE
 *   with no candidate; ERROR = the chain failed closed. The index file keeps <= 256 markets (boundStoredMarkets).
 * State is read UNACCRUED at the pin. liquidate() accrues first, which only raises debt, so an unhealthy row stays
 * unhealthy (no false positive); a row that only accrual tips over is missed until the next cycle's read.
 */
import fs from "node:fs";
import path from "node:path";
import { Buffer } from "node:buffer";

import {
  BROADCAST_CAPABLE, SafetyError, WAD, abiDecode, abiEncode, errText, eventTopic, keccak256, mulDivCeil, openScanQuorum,
  quantityToBig, toQuantity,
} from "./rpc_and_safety.mjs";
import { borrowersForMarket, isRangeLimitError, quorumBorrowLogs, readOnlyRpc, reorgLookbackBlocksFor, runBorrowerIndexer, writeFileAtomic0600 } from "./morpho_borrower_indexer.mjs";
import { morphoBlueLiquidationIncentiveFactorWad } from "./flashloan_optimal_sizer.mjs";
import { ABI, ORACLE_PRICE_SCALE, morphoSizingConfigFromEnv, toAssetsDown, toAssetsUp, toSharesUp } from "./morpho_preliq_watcher.mjs";
import { WRAPPED_NATIVE_BY_CHAIN } from "../keepers_evm/executor_v3_encoder.mjs";
import { planMorphoBlueExecutions } from "./morpho_blue_liq_exec.mjs";

export const SCANNER = "morpho_blue_liq";
export const MORPHO_BLUE_SINGLETON = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb";
export const MORPHO_BLUE_LIQ_CHAINS = Object.freeze({
  1: Object.freeze({ chain: "ethereum", morpho: MORPHO_BLUE_SINGLETON, deployBlock: 18_883_124n }),
  8453: Object.freeze({ chain: "base", morpho: MORPHO_BLUE_SINGLETON, deployBlock: 13_977_148n }),
});
export const CREATE_MARKET_TOPIC0 = eventTopic("CreateMarket(bytes32,(address,address,address,address,uint256))");
const PARAM_TYPES = ["address", "address", "address", "address", "uint256"];
const DATA_RE = /^0x[0-9a-fA-F]{320}$/;
const ID_RE = /^0x[0-9a-f]{64}$/;
const ADDR_RE = /^0x[0-9a-f]{40}$/;
const malformed = (m) => new SafetyError("RPC_MALFORMED", m);
const lc = (a) => String(a).toLowerCase();

/** Market id = keccak256(abi.encode(loanToken, collateralToken, oracle, irm, lltv)) (MarketParamsLib.id). */
export const marketIdOf = (params) => keccak256(Buffer.from(abiEncode(PARAM_TYPES, params).slice(2), "hex"));

/** On for a supported chain with >= 1 RPC URL and the Morpho index path set (no new env var: MORPHO_* + index path). */
export function morphoBlueLiqEnabled(cfg) {
  return Boolean(cfg?.enabled && MORPHO_BLUE_LIQ_CHAINS[cfg.chainId] && cfg.rpcUrls?.length && cfg.index?.path);
}

export function createMorphoBlueLiqState() {
  return { cursor: null, chunkBlocks: 10_000n, markets: new Map(), totals: new Map(), decimals: new Map(), usdPx: new Map(), droppedMarkets: 0n, loaded: false };
}

/**
 * USD numeraire (W69 exec PR): 6-decimal USD stablecoins count 1 raw unit = 1 micro-USD (a peg ASSUMPTION, used for
 * ranking and the profit -> wei conversion only; the executor's minProfit and the quote bind the money). Any other
 * token T is priced by the pinned oracle of its reference market: the stable-loan market with collateral T and the
 * largest totalBorrowAssets (>= $1M, so a fresh market with a hostile oracle cannot set it). usdPx is micro-USD per raw
 * unit x 1e36 (a Morpho oracle price with a 6-decimal loan token is exactly that).
 */
export const USD_STABLES = Object.freeze({
  1: Object.freeze(["0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", "0xdac17f958d2ee523a2206206994597c13d831ec7"]), // USDC, USDT
  8453: Object.freeze(["0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"]), // USDC
});
export const REF_MIN_BORROW_USD_MICRO = 10n ** 12n;
const isStable = (cid, tok) => (USD_STABLES[cid] ?? []).includes(tok);
/** token -> its reference market id, for every borrowed loan token and the wrapped native token (stables excluded). */
export function usdReferences(st, chainId) {
  const want = new Set([...st.totals].filter(([id, t]) => t > 0n && st.markets.has(id)).map(([id]) => st.markets.get(id).params.loanToken));
  if (WRAPPED_NATIVE_BY_CHAIN[chainId]) want.add(WRAPPED_NATIVE_BY_CHAIN[chainId]);
  const refs = new Map();
  for (const [id, tba] of [...st.totals].sort(([a], [b]) => (a < b ? -1 : 1))) {
    const p = st.markets.get(id)?.params;
    if (!p || !want.has(p.collateralToken) || isStable(chainId, p.collateralToken) || !isStable(chainId, p.loanToken) || st.decimals.get(p.loanToken) !== 6 || tba < REF_MIN_BORROW_USD_MICRO) continue;
    const cur = refs.get(p.collateralToken);
    if (!cur || tba > st.totals.get(cur)) refs.set(p.collateralToken, id);
  }
  return refs;
}
const usdOf = (st, tok, amount) => (st.usdPx?.has(tok) ? (amount * st.usdPx.get(tok)) / ORACLE_PRICE_SCALE : null);
/** raw loan units -> native wei: 1:1 for the wrapped native token, else pinned oracle USD over native USD (null if unpriced). */
export function toWeiOf(st, chainId, tok, nativePriceUsdWad = null) {
  const wn = WRAPPED_NATIVE_BY_CHAIN[chainId];
  if (tok === wn) return (raw) => raw;
  const px = st.usdPx.get(tok);
  const pxN = st.usdPx.get(wn);
  if (px === undefined) return () => null;
  if (pxN !== undefined) return (raw) => (raw * px) / pxN;
  return nativePriceUsdWad ? (raw) => (((raw * px) / ORACLE_PRICE_SCALE) * 10n ** 30n) / nativePriceUsdWad : () => null;
}

/**
 * Durable discovery (W69 exec PR): the CreateMarket cursor and market list, one file per chain next to the index
 * (morpho_blue_markets_<chainId>.json), written atomically (0600 temp, fsync, rename) after each discovery advance. On
 * load every field is validated and every id must hash its own params; anything else is MARKETS_CORRUPT: the chain
 * fails closed (ERROR) and the file is never overwritten, so a restart never rescans from the deploy block silently.
 */
export const MARKETS_SCHEMA = "apex.morpho_blue_markets.v1";
/**
 * r3: the ONE size limit, read by the loader and the writer through marketListFromBytes. ~350 bytes per market, so
 * ~47,900 markets fit. Morpho's API listed 1,930 markets on Ethereum and 4,509 on Base (2026-12-10). That leaves
 * about 10x headroom on Base, so the limit stays at 16 MiB and the bound in persistMarketList is only a safety net.
 */
export const MARKETS_FILE_MAX_BYTES = 16 * 1024 * 1024;
export const marketsFileFor = (cfg) => path.join(path.dirname(cfg.index.path), `morpho_blue_markets_${cfg.chainId}.json`);
export function serializeMarketList(st, { chainId, morpho }) {
  const markets = {};
  for (const id of [...st.markets.keys()].sort()) {
    const { createdBlock, params: p } = st.markets.get(id);
    markets[id] = { createdBlock: String(createdBlock), loanToken: p.loanToken, collateralToken: p.collateralToken, oracle: p.oracle, irm: p.irm, lltv: String(p.lltv) };
  }
  const droppedMarkets = String(st.droppedMarkets ?? 0n);
  return `${JSON.stringify({ schema: MARKETS_SCHEMA, chainId, morpho, cursor: st.cursor === null ? null : String(st.cursor), droppedMarkets, markets })}\n`;
}
export function parseMarketList(text, { chainId, morpho, deployBlock }) {
  const bad = (m) => new SafetyError("MARKETS_CORRUPT", m);
  const dec = (v, w) => {
    if (typeof v !== "string" || !/^(0|[1-9]\d{0,30})$/.test(v)) throw bad(`${w} must be a decimal string`);
    return BigInt(v);
  };
  let j;
  try {
    j = JSON.parse(text);
  } catch {
    throw bad("not JSON");
  }
  if (!j || typeof j !== "object" || Array.isArray(j) || j.schema !== MARKETS_SCHEMA) throw bad("schema mismatch");
  if (j.chainId !== chainId || j.morpho !== morpho) throw bad("file is for another chain or Morpho address");
  const cursor = j.cursor === null ? null : dec(j.cursor, "cursor");
  if (cursor !== null && cursor < deployBlock) throw bad("cursor is before the deploy block");
  const droppedMarkets = dec(j.droppedMarkets, "droppedMarkets");
  if (!j.markets || typeof j.markets !== "object" || Array.isArray(j.markets)) throw bad("markets must be an object");
  const markets = new Map();
  for (const [id, m] of Object.entries(j.markets)) {
    if (!ID_RE.test(id) || !m || typeof m !== "object" || cursor === null) throw bad("bad market entry");
    const p = { loanToken: m.loanToken, collateralToken: m.collateralToken, oracle: m.oracle, irm: m.irm, lltv: dec(m.lltv, "lltv") };
    if (![p.loanToken, p.collateralToken, p.oracle, p.irm].every((a) => typeof a === "string" && ADDR_RE.test(a)) || p.lltv >= WAD) throw bad("bad market params");
    const createdBlock = dec(m.createdBlock, "createdBlock");
    if (createdBlock < deployBlock || createdBlock > cursor) throw bad("createdBlock is outside [deployBlock, cursor]");
    if (marketIdOf([p.loanToken, p.collateralToken, p.oracle, p.irm, p.lltv]) !== id) throw bad("market id does not hash its params");
    markets.set(id, { createdBlock, params: p });
  }
  return { cursor, markets, droppedMarkets };
}
/** r3: THE definition of a loadable market-list file, used by the loader and the writer: size cap, UTF-8, parse. */
export function marketListFromBytes(bytes, opts) {
  if (!Buffer.isBuffer(bytes) || bytes.length > MARKETS_FILE_MAX_BYTES) throw new SafetyError("MARKETS_CORRUPT", `over the ${MARKETS_FILE_MAX_BYTES}-byte size cap`);
  return parseMarketList(bytes.toString("utf8"), opts);
}
/** Missing file: null (first run). Symlink, non-file, oversize, unreadable or invalid: SafetyError (file untouched). */
export function loadMarketList(file, opts) {
  let bytes;
  try {
    const st = fs.lstatSync(file);
    // the size pre-check only avoids reading a huge file; marketListFromBytes applies the same cap to what was read
    if (st.isSymbolicLink() || !st.isFile() || st.size > MARKETS_FILE_MAX_BYTES) throw new SafetyError("MARKETS_CORRUPT", "not a regular file under the size cap");
    bytes = fs.readFileSync(file);
  } catch (e) {
    if (e?.code === "ENOENT") return null;
    if (e instanceof SafetyError) throw e;
    throw new SafetyError("MARKETS_UNREADABLE", e?.code || "read failed");
  }
  return marketListFromBytes(bytes, opts);
}
/**
 * r3: which markets a list over the size cap keeps, best first. First the markets the last pinned read showed borrowing,
 * in scan order (selectMarkets: USD borrow, then unpriced, id on ties). Then every other market, newest createdBlock
 * first, id ascending on ties. A market that has not borrowed for longest is dropped first.
 */
export function marketKeepOrder(st) {
  const borrowing = selectMarkets(st, Infinity);
  const first = new Set(borrowing);
  const rest = [...st.markets.keys()].filter((id) => !first.has(id));
  rest.sort((a, b) => cmpDesc(st.markets.get(a).createdBlock, st.markets.get(b).createdBlock) || cmpAsc(a, b));
  return [...borrowing, ...rest];
}
/**
 * r2 + r3 (Codex at 306fdf88): the write-time check IS the loader: marketListFromBytes (same size cap, UTF-8 decode,
 * parse, per-market id hash, cursor/createdBlock rules) runs on the exact bytes handed to the atomic temp-write +
 * rename. The bytes must re-serialize to themselves with the same cursor. Anything else is MARKETS_SELF_CHECK_FAILED,
 * nothing is written and the existing file is left byte for byte. A list over MARKETS_FILE_MAX_BYTES is bounded:
 * the longest marketKeepOrder prefix that fits is written. Dropped markets leave the in-memory state too, and the
 * file's droppedMarkets counter grows. The cursor has passed them, so they are not rediscovered. Any
 * droppedMarkets > 0 keeps discovery at MARKETS_FILE_TOO_LARGE (chain DEGRADED), including after a restart.
 * The counter counts drop events, so a market re-read inside the reorg lookback and dropped again counts twice.
 * Returns { bytes, markets, dropped }.
 */
export function persistMarketList(file, st, { chainId, morpho, deployBlock }) {
  const ids = { chainId, morpho };
  let next = st;
  let text = serializeMarketList(st, ids);
  if (Buffer.byteLength(text, "utf8") > MARKETS_FILE_MAX_BYTES) {
    const order = marketKeepOrder(st);
    const worst = { cursor: st.cursor, markets: new Map(), droppedMarkets: (st.droppedMarkets ?? 0n) + BigInt(order.length) };
    let used = Buffer.byteLength(serializeMarketList(worst, ids), "utf8") - 1; // the header with the widest counter
    const empty = Buffer.byteLength(serializeMarketList({ cursor: st.cursor, markets: new Map() }, ids), "utf8");
    let n = 0;
    for (; n < order.length; n++) {
      const one = serializeMarketList({ cursor: st.cursor, markets: new Map([[order[n], st.markets.get(order[n])]]) }, ids);
      const add = Buffer.byteLength(one, "utf8") - empty + 1; // this entry plus its comma
      if (used + add > MARKETS_FILE_MAX_BYTES) break;
      used += add;
    }
    next = { cursor: st.cursor, markets: new Map(order.slice(0, n).map((id) => [id, st.markets.get(id)])), droppedMarkets: (st.droppedMarkets ?? 0n) + BigInt(order.length - n) };
    text = serializeMarketList(next, ids);
  }
  const bytes = Buffer.from(text, "utf8");
  let back;
  try {
    back = marketListFromBytes(bytes, { chainId, morpho, deployBlock });
  } catch (e) {
    throw new SafetyError("MARKETS_SELF_CHECK_FAILED", `loader would reject it: ${errText(e, 120)}`);
  }
  if (back.cursor !== next.cursor || serializeMarketList(back, ids) !== text) throw new SafetyError("MARKETS_SELF_CHECK_FAILED", "the loaded list does not re-serialize to the written bytes");
  writeFileAtomic0600(file, bytes);
  const dropped = st.markets.size - next.markets.size;
  if (next !== st) {
    for (const id of [...st.markets.keys()]) if (!next.markets.has(id)) (st.markets.delete(id), st.totals.delete(id));
    st.droppedMarkets = next.droppedMarkets;
  }
  return { bytes: bytes.length, markets: st.markets.size, dropped };
}

/** One CreateMarket log -> { marketId, blockNumber, params } (null if removed). Its id must hash its own params. */
export function parseCreateMarketLog(log, { morpho, fromBlock, toBlock }) {
  if (!log || typeof log !== "object") throw malformed("log is not an object");
  if (log.removed === true) return null;
  if (lc(log.address) !== morpho) throw malformed("log was emitted by another contract");
  const t = log.topics;
  if (!Array.isArray(t) || t.length !== 2 || lc(t[0]) !== CREATE_MARKET_TOPIC0 || !ID_RE.test(lc(t[1]))) throw malformed("not a CreateMarket log");
  if (typeof log.data !== "string" || !DATA_RE.test(log.data)) throw malformed("CreateMarket data is not 5 words");
  const [loanToken, collateralToken, oracle, irm, lltv] = abiDecode(PARAM_TYPES, log.data).map((v) => (typeof v === "string" ? lc(v) : v));
  const params = { loanToken, collateralToken, oracle, irm, lltv };
  if (marketIdOf([loanToken, collateralToken, oracle, irm, lltv]) !== lc(t[1])) throw malformed("CreateMarket id does not hash its params");
  if (lltv >= WAD) throw malformed("lltv >= 1");
  const blockNumber = quantityToBig(log.blockNumber, "log.blockNumber");
  if (blockNumber < fromBlock || blockNumber > toBlock) throw malformed("log block is outside the requested range");
  return { marketId: lc(t[1]), blockNumber, params };
}

/** Exact Morpho health at one state (Morpho._isHealthy). hfWad is display only; the boundary is the integer compare. */
export function morphoBlueHealth({ collateral, borrowShares, totalBorrowAssets, totalBorrowShares, price, lltv }) {
  const borrowed = toAssetsUp(borrowShares, totalBorrowAssets, totalBorrowShares);
  const maxBorrow = (((collateral * price) / ORACLE_PRICE_SCALE) * lltv) / WAD;
  return { borrowed, maxBorrow, liquidatable: borrowShares > 0n && maxBorrow < borrowed, hfWad: borrowed > 0n ? (maxBorrow * WAD) / borrowed : null };
}

/** The largest liquidate() this position allows (Morpho Blue has no close factor), with liquidate()'s own rounding. */
export function sizeMorphoBlueLiquidation({ collateral, borrowShares: bs, totalBorrowAssets: tba, totalBorrowShares: tbs, price, lltv }) {
  if (!(price > 0n) || !(bs > 0n) || !(collateral > 0n)) return { status: "NOTHING_TO_SEIZE" };
  const lif = morphoBlueLiquidationIncentiveFactorWad(lltv);
  const seizeAll = (((toAssetsDown(bs, tba, tbs) * lif) / WAD) * ORACLE_PRICE_SCALE) / price;
  const repayAll = seizeAll <= collateral;
  const seized = repayAll ? seizeAll : collateral;
  const repaidShares = repayAll ? bs : toSharesUp(mulDivCeil(mulDivCeil(collateral, price, ORACLE_PRICE_SCALE), WAD, lif), tba, tbs);
  if (repaidShares > bs) return { status: "ROUNDING_EDGE", liquidationIncentiveFactorWad: lif }; // liquidate() would underflow
  const repaidAssets = toAssetsUp(repaidShares, tba, tbs);
  const seizedValue = (seized * price) / ORACLE_PRICE_SCALE;
  return {
    status: "SIZED", mode: repayAll ? "REPAY_ALL_SHARES" : "SEIZE_ALL_COLLATERAL", liquidationIncentiveFactorWad: lif,
    seizedAssets: seized, repaidShares, repaidAssets, seizedValueLoanAssets: seizedValue,
    incentiveLoanAssets: seizedValue > repaidAssets ? seizedValue - repaidAssets : 0n, badDebtShares: bs - repaidShares,
    liquidateArgs: { seizedAssets: repayAll ? 0n : seized, repaidShares: repayAll ? bs : 0n }, // exactly one is non-zero
  };
}

const scale18 = (amount, dec) => (dec <= 18 ? amount * 10n ** BigInt(18 - dec) : amount / 10n ** BigInt(dec - 18));
const cmpDesc = (x, y) => (x === y ? 0 : x === null ? 1 : y === null ? -1 : x > y ? -1 : 1);
const cmpAsc = (a, b) => (a < b ? -1 : a > b ? 1 : 0);
/**
 * Markets the previous pinned read showed borrowing: largest USD borrow first (pinned-oracle usdPx); markets whose loan
 * token has no USD price after them, by 18-decimal borrow; id ascending on ties. r2 (Codex at f38ba4ea): a total
 * order. Two priced markets with equal USD go straight to the id (the 18-decimal size never breaks a USD tie); the
 * 18-decimal size orders unpriced markets only.
 */
export function selectMarkets(st, maxMarkets) {
  return [...st.totals].filter(([id, tba]) => tba > 0n && st.markets.has(id) && st.decimals.has(st.markets.get(id).params.loanToken))
    .map(([id, tba]) => {
      const tok = st.markets.get(id).params.loanToken;
      return [id, usdOf(st, tok, tba), scale18(tba, st.decimals.get(tok))];
    })
    .sort(([a, u, x], [b, v, y]) => cmpDesc(u, v) || (u === null && v === null ? cmpDesc(x, y) : 0) || cmpAsc(a, b)).slice(0, maxMarkets).map(([id]) => id);
}

/** Advance the CreateMarket cursor through the pinned quorum. Returns this cycle's discovery report. */
async function discoverMarkets(st, ro, q, { morpho, deployBlock, lookback, maxChunks }) {
  const head = q.head.number;
  const providers = q.scanProviders.map((p) => {
    let w = null;
    return { provider: p.provider, call: ro.guard(p), pinned: () => (w ??= Promise.resolve().then(() => q.confirmPin(p))), reconfirm: () => Promise.resolve().then(() => q.confirmPin(p)) };
  });
  const rep = { status: "OK", error: null, chunks: 0, newMarkets: 0 };
  // r2 (Codex at f38ba4ea): a pin behind the saved cursor (a lagging quorum or a restart onto slower providers) never
  // moves the cursor backwards: markets created after the pin would sit past the cursor and the next load would be
  // MARKETS_CORRUPT. Nothing is read or written this cycle; the existing file is kept.
  if (st.cursor !== null && head < st.cursor) {
    return { ...rep, status: "MARKETS_PIN_BEHIND_CURSOR", error: `pin ${head} < cursor ${st.cursor}`, cursor: st.cursor, behindBlocks: 0n, complete: false, markets: st.markets.size };
  }
  let from = st.cursor === null ? deployBlock : st.cursor + 1n - lookback;
  if (from < deployBlock) from = deployBlock;
  while (from <= head && rep.chunks < maxChunks) {
    const to = from + st.chunkBlocks - 1n < head ? from + st.chunkBlocks - 1n : head;
    const filter = { address: morpho, fromBlock: toQuantity(from), toBlock: toQuantity(to), topics: [CREATE_MARKET_TOPIC0] };
    const found = new Map();
    const parse = (logs) => {
      if (!Array.isArray(logs)) throw malformed("eth_getLogs did not return an array");
      const out = new Map();
      for (const l of logs.filter((x) => lc(x?.address) === morpho)) {
        const m = parseCreateMarketLog(l, { morpho, fromBlock: from, toBlock: to });
        if (!m) continue;
        (out.get(m.blockNumber) ?? out.set(m.blockNumber, new Set()).get(m.blockNumber)).add(m.marketId);
        found.set(m.marketId, m);
      }
      return out;
    };
    let agreed;
    try {
      agreed = await quorumBorrowLogs(providers, filter, parse, { what: `CreateMarket logs [${from}, ${to}]` });
    } catch (e) {
      if (isRangeLimitError(e) && st.chunkBlocks > 500n) {
        st.chunkBlocks = st.chunkBlocks / 2n > 500n ? st.chunkBlocks / 2n : 500n;
        continue;
      }
      rep.status = isRangeLimitError(e) ? "RANGE_LIMIT_AT_FLOOR" : e?.code ?? "RPC_ERROR";
      rep.error = errText(e, 160);
      break;
    }
    for (const [block, ids] of agreed) {
      for (const id of ids) {
        if (!st.markets.has(id)) rep.newMarkets++;
        st.markets.set(id, { createdBlock: block, params: found.get(id).params });
      }
    }
    if (st.cursor === null || to > st.cursor) st.cursor = to; // r2: never backwards (a lookback re-read ends at or past it)
    rep.chunks++;
    from = to + 1n;
  }
  const behindBlocks = st.cursor === null ? head - deployBlock + 1n : head - st.cursor;
  // r2: the chunk budget ran out before the pin: an in-progress backfill, never "OK" (complete through the pin)
  if (rep.status === "OK" && behindBlocks > 0n) rep.status = "BACKFILL_IN_PROGRESS";
  return { ...rep, cursor: st.cursor, behindBlocks, complete: rep.status === "OK", markets: st.markets.size };
}

/**
 * r2: one indexer market result -> its summary row. complete only when the market's own run is OK and its index reaches
 * the pin; OK-but-short (the chunk budget ran out) is BACKFILL_IN_PROGRESS with the blocks still to read.
 */
function indexRow(r, head) {
  const complete = r.status === "OK" && r.complete === true;
  const last = r.lastIndexedBlock ?? (typeof r.fromBlock === "bigint" ? r.fromBlock - 1n : null);
  const remainingBlocks = last === null ? null : head > last ? head - last : 0n;
  return { status: r.status === "OK" && !complete ? "BACKFILL_IN_PROGRESS" : r.status, complete, borrowers: r.borrowers, lastIndexedBlock: r.lastIndexedBlock, remainingBlocks };
}

/**
 * One chain's cycle. Never throws: a chain-level failure is status ERROR with its code; per-market trouble is in
 * markets[id].status. `rpc` must be a makeFailoverRpc client over >= 2 distinct providers (rpc.providers).
 */
export async function scanMorphoBlueLiq({ cfg, rpc = null, nowMs, cycle = 1, morphoState = null, maxMarkets = 32, maxDiscoveryChunks = 16, maxPositions = 4000, maxCandidates = 50 }) {
  const out = { scanner: SCANNER, status: "OK", error: null, evaluated: 0, candidates: [], summary: {} };
  const chainCfg = MORPHO_BLUE_LIQ_CHAINS[cfg?.chainId];
  if (!morphoBlueLiqEnabled(cfg) || !rpc) return { ...out, status: "DISABLED" };
  const morpho = MORPHO_BLUE_SINGLETON;
  if (cfg.morpho && lc(cfg.morpho) !== morpho) return { ...out, status: "ERROR", error: "MORPHO_ADDRESS_MISMATCH" };
  const st = morphoState ? (morphoState.blueLiq ??= new Map()).get(cfg.chainId) ?? morphoState.blueLiq.set(cfg.chainId, createMorphoBlueLiqState()).get(cfg.chainId) : createMorphoBlueLiqState();
  const t0 = performance.now();
  const ms = {};
  const lap = (k, t) => (ms[k] = Math.round(performance.now() - t));
  const s = { chainId: cfg.chainId, chain: chainCfg.chain, morpho, liveBroadcastCapable: BROADCAST_CAPABLE, latencyMs: ms };
  try {
    const mfile = marketsFileFor(cfg);
    if (!st.loaded) {
      Object.assign(st, loadMarketList(mfile, { chainId: cfg.chainId, morpho, deployBlock: chainCfg.deployBlock }) ?? {}, { loaded: true });
    }
    const ro = readOnlyRpc(rpc);
    const q = await openScanQuorum(rpc, { chainId: cfg.chainId, nowMs, maxHeadLagS: cfg.maxHeadLagS });
    lap("pin", t0);
    Object.assign(s, { pinnedBlock: q.head.number, pinnedBlockHash: q.head.hash, providers: q.providers });
    const lookback = reorgLookbackBlocksFor(cfg.blockTimeMs ?? 12_000n);
    const selected = selectMarkets(st, maxMarkets);
    const t1 = performance.now();
    const indexRun = selected.length === 0 ? Promise.resolve(null) : runBorrowerIndexer({
      rpc, file: path.join(path.dirname(cfg.index.path), `morpho_blue_liq_index_${cfg.chainId}.json`), chainId: cfg.chainId, morpho,
      markets: selected.map((id) => ({ marketId: id, startBlock: st.markets.get(id).createdBlock })), headBlock: q.head.number,
      reorgLookbackBlocks: lookback, maxChunksPerMarket: cfg.index.maxChunksPerMarket, maxBorrowersPerMarket: cfg.index.maxBorrowersPerMarket,
      pruneZeroBorrowShares: cycle % 64 === 0, quorum: { providers: q.scanProviders, callMany: q.callMany, confirmPin: q.confirmPin, head: q.head.number },
      // r2: the stored file stays within the indexer's own 256-market load limit as the selection rotates; the
      // un-selected markets still borrowing most keep their progress, the rest are dropped (rebuilt if they return)
      retainMarkets: selectMarkets(st, Infinity),
    }).catch((e) => ({ error: `${e?.code ?? "INDEX_FAILED"}: ${errText(e, 120)}` }));
    const [discovery, idx] = await Promise.all([discoverMarkets(st, ro, q, { morpho, deployBlock: chainCfg.deployBlock, lookback, maxChunks: maxDiscoveryChunks }), indexRun]);
    lap("discoverAndIndex", t1);
    if (discovery.chunks > 0) {
      try {
        const w = persistMarketList(mfile, st, { chainId: cfg.chainId, morpho, deployBlock: chainCfg.deployBlock });
        Object.assign(discovery, { markets: w.markets, droppedThisCycle: w.dropped });
      } catch (e) {
        Object.assign(discovery, { status: e?.code === "MARKETS_SELF_CHECK_FAILED" ? e.code : "PERSIST_FAILED", error: errText(e, 120) });
      }
    }
    // r3: a bounded list is not exhaustive. The chain stays DEGRADED until the owner raises MARKETS_FILE_MAX_BYTES and rebuilds the file.
    if ((st.droppedMarkets ?? 0n) > 0n) {
      Object.assign(discovery, { droppedMarkets: st.droppedMarkets, complete: false });
      if (discovery.status === "OK" || discovery.status === "BACKFILL_IN_PROGRESS") Object.assign(discovery, { status: "MARKETS_FILE_TOO_LARGE", error: `${st.droppedMarkets} market(s) dropped to fit ${MARKETS_FILE_MAX_BYTES} bytes` });
    }
    s.discovery = discovery;
    s.index = idx?.error ? { status: "ERROR", error: idx.error } : idx ? Object.fromEntries(Object.entries(idx.markets).map(([id, r]) => [id, indexRow(r, q.head.number)])) : null;
    if (idx && !idx.error) s.indexEvictedMarkets = idx.evictedMarkets ?? 0;
    // r2: a selected market whose index run is not OK this cycle (providers disagreed on a Borrow-log window, RPC error,
    // malformed log, range floor, head behind the index) yields no candidate: its borrower set is not proven at the pin
    const indexStatusOf = (id) => (idx?.error ? "ERROR" : idx?.markets?.[id]?.status ?? "MISSING");

    // the health round: one pinned quorum batch
    const items = [];
    const at = (it) => items.push(it) - 1;
    const known = [...st.markets.keys()].sort();
    const mIdx = new Map(known.map((id) => [id, at({ target: morpho, fn: ABI.market, args: [id] })]));
    const decIdx = new Map();
    for (const id of known) {
      const tok = st.markets.get(id).params.loanToken;
      if (!st.decimals.has(tok) && !decIdx.has(tok)) decIdx.set(tok, at({ target: tok, fn: ABI.decimals, args: [] }));
    }
    const refIdx = [...usdReferences(st, cfg.chainId)].map(([tok, id]) => [tok, id, at({ target: st.markets.get(id).params.oracle, fn: ABI.oraclePrice, args: [] })]);
    let budget = maxPositions;
    let capped = 0;
    const sel = selected.map((id) => {
      const indexStatus = indexStatusOf(id);
      const all = idx?.index && indexStatus === "OK" ? borrowersForMarket(idx.index, id) : [];
      const borrowers = all.slice(0, budget);
      budget -= borrowers.length;
      capped += all.length - borrowers.length;
      const p = st.markets.get(id).params;
      return { id, p, indexStatus, pIdx: at({ target: morpho, fn: ABI.idToMarketParams, args: [id] }), oIdx: at({ target: p.oracle, fn: ABI.oraclePrice, args: [] }),
        rows: borrowers.map((b) => [b, at({ target: morpho, fn: ABI.position, args: [id, b] })]) };
    });
    const t2 = performance.now();
    const r = await q.callMany(items);
    lap("healthRound", t2);
    s.healthRound = { calls: items.length, chunksPerProvider: Math.ceil(items.length / 146) };
    for (const [tok, i] of decIdx) if (r[i].ok) st.decimals.set(tok, Number(r[i].value[0]));
    for (const [id, i] of mIdx) {
      if (r[i].ok && r[i].value[4] > 0n) st.totals.set(id, r[i].value[2]); // market(): [tsa, tss, tba, tbs, lastUpdate, fee]
      else st.totals.delete(id); // never created at this pin (an orphaned CreateMarket) or unreadable: not selected
    }
    st.usdPx = new Map((USD_STABLES[cfg.chainId] ?? []).filter((t) => st.decimals.get(t) === 6).map((t) => [t, ORACLE_PRICE_SCALE]));
    for (const [tok, , i] of refIdx) if (r[i].ok && r[i].value[0] > 0n) st.usdPx.set(tok, r[i].value[0]);
    s.usdReferences = Object.fromEntries(refIdx.filter(([tok]) => st.usdPx.has(tok)).map(([tok, id]) => [tok, id]));

    const markets = {};
    const cands = [];
    for (const { id, p, indexStatus, pIdx, oIdx, rows } of sel) {
      const m = r[mIdx.get(id)];
      const pr = r[pIdx];
      const px = r[oIdx];
      const fail = (status) => (markets[id] = { status, borrowers: rows.length });
      if (indexStatus !== "OK") { markets[id] = { status: "INDEX_INCOMPLETE", index: indexStatus, borrowers: 0 }; continue; }
      if (!m.ok || m.value[4] === 0n) { fail("NOT_CREATED"); continue; }
      if (!pr.ok || pr.value.map((v) => (typeof v === "string" ? lc(v) : v)).join() !== [p.loanToken, p.collateralToken, p.oracle, p.irm, p.lltv].join()) { fail("PARAMS_MISMATCH"); continue; }
      if (!px.ok) { fail("ORACLE_REVERTED"); continue; }
      const price = px.value[0];
      if (!(price > 0n)) { fail("ORACLE_ZERO"); continue; }
      const [, , totalBorrowAssets, totalBorrowShares] = m.value;
      let open = 0;
      let liquidatable = 0;
      for (const [borrower, i] of rows) {
        if (!r[i].ok) continue;
        const [, borrowShares, collateral] = r[i].value;
        if (borrowShares === 0n) continue;
        open++;
        const pos = { collateral, borrowShares, totalBorrowAssets, totalBorrowShares, price, lltv: p.lltv };
        const h = morphoBlueHealth(pos);
        if (!h.liquidatable) continue;
        liquidatable++;
        cands.push({ marketId: id, borrower, loanToken: p.loanToken, collateralToken: p.collateralToken, oracle: p.oracle, irm: p.irm, loanDecimals: st.decimals.get(p.loanToken) ?? null,
          oraclePrice: price, lltvWad: p.lltv, borrowedAssets: h.borrowed, maxBorrowAssets: h.maxBorrow, hfWad: h.hfWad,
          plan: sizeMorphoBlueLiquidation(pos), pricedAtBlock: q.head.number, pricedAtBlockHash: q.head.hash, executable: false, broadcast: false });
      }
      out.evaluated += open;
      markets[id] = { status: "OK", borrowers: rows.length, open, liquidatable, oraclePrice: price };
    }
    // USD ranking (pinned oracle prices, exact integers): incentive, then seized value; unpriced rows last, by 18-dec repay
    for (const c of cands) {
      const sized = c.plan.status === "SIZED";
      Object.assign(c, { incentiveUsdMicro: sized ? usdOf(st, c.loanToken, c.plan.incentiveLoanAssets) : null, valueUsdMicro: usdOf(st, c.loanToken, sized ? c.plan.seizedValueLoanAssets : c.borrowedAssets) });
    }
    const norm = (c) => scale18(c.plan.repaidAssets ?? 0n, c.loanDecimals ?? 18);
    cands.sort((a, b) => cmpDesc(a.incentiveUsdMicro, b.incentiveUsdMicro) || cmpDesc(a.valueUsdMicro, b.valueUsdMicro) || cmpDesc(norm(a), norm(b)) || (`${a.marketId}${a.borrower}` < `${b.marketId}${b.borrower}` ? -1 : 1));
    out.candidates = cands.slice(0, maxCandidates);
    if (cfg.blueLiqExec && out.candidates.length) {
      const nativePx = cfg.nativePriceUsdWad ?? null;
      s.execution = await planMorphoBlueExecutions({
        q, chainId: cfg.chainId, morpho, executor: cfg.blueLiqExec.executor ?? null, candidates: out.candidates, sizing: cfg.sizing ?? morphoSizingConfigFromEnv({}),
        toWeiFor: (c) => toWeiOf(st, cfg.chainId, c.loanToken, nativePx), maxExec: cfg.blueLiqExec.maxExec ?? 8,
      });
    }
    Object.assign(s, { selectedMarkets: selected.length, markets, candidates: cands.length, positionsSkippedByCap: capped });
    // r2 coverage: OK only when discovery and every selected market's index are complete through the pin and no market
    // this read found borrowing is still waiting for its first index run; a budget-limited backfill is
    // BACKFILL_IN_PROGRESS (candidates found so far are real, the list is not exhaustive); any failure is DEGRADED.
    // r3: derived per selected market from the same index result the market rows use: an index-wide error (corrupt or
    // unloadable file), a missing row or a market row INDEX_INCOMPLETE is incomplete, never vacuously complete, and
    // remaining work that cannot be known (index-wide error, a row without a cursor) is null, never 0.
    const indexState = idx?.error ? "ERROR" : "OK";
    const rowOf = (id) => (idx?.error ? null : s.index?.[id] ?? null);
    const incompleteMarkets = selected.filter((id) => !rowOf(id)?.complete || markets[id]?.status === "INDEX_INCOMPLETE");
    const indexRows = selected.map(rowOf);
    const remainingKnown = indexState === "OK" && indexRows.every((x) => x && (x.complete || typeof x.remainingBlocks === "bigint"));
    const pendingMarkets = selectMarkets(st, maxMarkets).filter((id) => !selected.includes(id)).length;
    s.coverage = {
      completeThroughPin: discovery.complete === true && indexState === "OK" && incompleteMarkets.length === 0 && pendingMarkets === 0,
      indexState, incompleteMarkets,
      discoveryRemainingBlocks: discovery.behindBlocks, pendingMarkets,
      indexRemainingBlocks: remainingKnown ? indexRows.reduce((a, x) => a + (x.complete ? 0n : x.remainingBlocks), 0n) : null,
    };
    const inProgress = (x) => x === "OK" || x === "BACKFILL_IN_PROGRESS";
    const indexBad = indexState === "ERROR" || indexRows.some((x) => !x || !inProgress(x.status));
    if (!inProgress(discovery.status) || indexBad || Object.values(markets).some((x) => x.status !== "OK")) out.status = "DEGRADED";
    else if (!s.coverage.completeThroughPin) out.status = "BACKFILL_IN_PROGRESS";
  } catch (e) {
    Object.assign(out, { status: "ERROR", error: e?.code ?? "SCAN_FAILED" });
    s.detail = errText(e, 200);
  }
  lap("total", t0);
  return { ...out, summary: s };
}

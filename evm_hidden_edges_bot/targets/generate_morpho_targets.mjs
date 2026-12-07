#!/usr/bin/env node
/**
 * APEX W69 (Lane B data) — generator for the evm_hidden_edges_bot Morpho Blue PreLiquidation targets
 * (MORPHO_BLUE per chain, MORPHO_TARGETS_FILE market-only rows).
 *
 * Writes, next to this script (or --out DIR):
 *   morpho_markets_<chainId>.json        the MORPHO_TARGETS_FILE the bot reads (parseTargets, market-only rows):
 *                                        { chainId, morphoBlue, targets: [{ marketId, preLiquidation, loanPriceUsd, label }] }.
 *                                        No borrower is listed: the bot's own Borrow-log discovery and durable index
 *                                        find the borrowers of these markets at run time.
 *   morpho_targets.provenance.json       every address (chain id, role, source, block, date, checks), every market and
 *                                        PreLiquidation contract left out and why, and the owner asks.
 *   morpho_owner_book.markets.json       owner-book `morphoMarkets` + loan `tokens` for scripts/generate_bot_routes.mjs
 *                                        (on-chain loan / collateral tokens; the unwind fee, minProfit and router are
 *                                        the owner's: the route drafts stay needs_owner until they are added).
 *   reviewed_public_ids.json             the exact-value list apex/security_audit.py reads (REVIEWED_PUBLIC_ID_LISTS): per
 *                                        covered file, every 0x + 64-hex market id it holds (reviewedPublicIds). The
 *                                        provenance holds none (all its bytes32 are bare hex), so it is not covered.
 *
 * Sources. Contract addresses per chain are the ones published in morpho-org/sdks packages/morpho-ts/src/addresses.ts
 * (`blue`, `preLiquidationFactory`, `chainlinkOracleFactory`, `adaptiveCurveIrm`); each is then checked on chain at one
 * pinned block (head minus 5): code everywhere, Morpho.owner() non-zero, Morpho.isIrmEnabled(adaptiveCurveIrm),
 * PreLiquidationFactory.MORPHO() == Morpho. Markets are discovered on chain only: every PreLiquidationFactory
 * CreatePreLiquidation log from the factory's first block with code (binary search on eth_getCode) to the pinned block.
 * Each PreLiquidation contract must then pass, at the pinned block:
 *   factory.isPreLiquidation(pl); pl.MORPHO() == Morpho; pl.ID() and pl.preLiquidationParams() equal the log;
 *   keccak256(abi.encode(Morpho.idToMarketParams(id))) == id (the id is a real market of THIS Morpho);
 *   the market's IRM is the AdaptiveCurveIRM the bot models; preLltv < lltv;
 *   loan token in the allowlist: the depeg generator's TOKEN_ANCHORS (USD stablecoins pinned by address, in the
 *     Uniswap / CoinGecko token lists, symbol() / decimals() on chain), so loanPriceUsd "1" is a true statement;
 *   verified oracle: the market oracle AND the PreLiquidation oracle are MorphoChainlinkOracleV2 instances
 *     (chainlinkOracleFactory.isMorphoChainlinkOracleV2), price() > 0, and the two prices within 5 %;
 *   liquidity: market(id) totalSupplyAssets and totalBorrowAssets at or above the floors (USD at 1);
 *   opt-ins: at least one borrower currently authorizes the contract (Morpho SetAuthorization logs, each re-checked
 *     with Morpho.isAuthorized at the pinned block). With several qualifying contracts on one market the one with the
 *     most current opt-ins is kept (the bot's market-only form takes exactly one PreLiquidation per market).
 *
 * Read-only: every request goes through the bot's own rpc_and_safety.makeRpc, whose READ_ONLY_METHODS allowlist refuses
 * any send method before I/O; this script uses eth_chainId, eth_blockNumber, eth_getBlockByNumber, eth_getCode, eth_call
 * and eth_getLogs. No key is read, nothing is signed or sent. Requests carry a generic User-Agent.
 *   node evm_hidden_edges_bot/targets/generate_morpho_targets.mjs [--chains 1] [--verify-chains 8453,...] [--rpc-<id> URL]
 *        [--archive-rpc-<id> URL] [--out DIR]
 *        [--min-supply-usd 100000] [--min-borrow-usd 50000]
 * Regenerating moves blocks, liquidity and opt-in counts and may add or drop markets: review the diff.
 */

import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { abiEncode, defineFn, eventTopic, keccak256, makeRpc, multicall3, quantityToBig, toQuantity } from "../rpc_and_safety.mjs";
import { parseTargets } from "../morpho_preliq_watcher.mjs";
import {
  FN, GENERATOR_SCHEMA, fetchJson, genericFetch, isAddress, lc, mapLimit, parseFlags, stableJson, writeOutputs,
} from "../../stablecoin_depeg_bot/targets/target_gen_common.mjs";
import { SOURCES, TOKEN_ANCHORS, tokenListHas } from "../../stablecoin_depeg_bot/targets/generate_depeg_targets.mjs";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
export const PROVENANCE_FILE = "morpho_targets.provenance.json";
export const OWNER_BOOK_FILE = "morpho_owner_book.markets.json";
export const REVIEWED_IDS_FILE = "reviewed_public_ids.json";
export const REVIEWED_IDS_SCHEMA = "apex.reviewed_public_ids.v1";
/** Repo path of a file this script writes (the reviewed list names repo paths, whatever --out is). */
export const repoPathOf = (name) => `evm_hidden_edges_bot/targets/${name}`;
export const marketsFileName = (chainId) => `morpho_markets_${chainId}.json`;
export const REGEN_COMMAND = "node evm_hidden_edges_bot/targets/generate_morpho_targets.mjs";
export const MORPHO_SDK_ADDRESSES = "https://raw.githubusercontent.com/morpho-org/sdks/main/packages/morpho-ts/src/addresses.ts";
export const DEFAULT_MIN_SUPPLY_USD = 100_000n;
export const DEFAULT_MIN_BORROW_USD = 50_000n;
/** Market oracle vs PreLiquidation oracle: more than this apart and the row is left out. */
export const MAX_ORACLE_DIVERGENCE_BPS = 500n;
/**
 * Markets are scanned on Ethereum by default. Base and Arbitrum have loan-token anchors too, but no key-free endpoint
 * found on 2026-12-07 serves their years of PreLiquidationFactory / SetAuthorization logs (Tenderly's public gateway
 * caps recent ranges at 1,000 blocks, publicnode refuses archive reads, others cap at 10-100 blocks): scan them with
 * an archive RPC of your own, e.g. --chains 8453 --rpc-8453 <url>. Their MORPHO_BLUE is verified on chain either way.
 */
export const DEFAULT_CHAINS = Object.freeze([1]);
/** Chains whose Morpho deployment is verified (MORPHO_BLUE) without a market scan by default (--verify-chains). */
export const DEFAULT_VERIFY_CHAINS = Object.freeze([8453, 42161, 10, 130, 480, 999]);

/**
 * Per chain: Morpho deployment (morpho-org/sdks addresses.ts) and a public, key-free RPC. Market scans read years of
 * logs, so the scanned chains default to Tenderly's public gateway (archive eth_getLogs over wide windows; most public
 * endpoints refuse old blocks or cap a window at 10-100 blocks); `archiveRpc` answers only the historical eth_getCode
 * of the log-scan lower bound. Markets are scanned only where a loan-token allowlist exists (TOKEN_ANCHORS); elsewhere
 * only MORPHO_BLUE is verified. `maxLogSpan` is the first eth_getLogs window (halved on any refusal).
 */
export const MORPHO_CHAINS = Object.freeze({
  1: { name: "ethereum", rpc: "https://mainnet.gateway.tenderly.co", archiveRpc: "https://eth.drpc.org", maxLogSpan: 1_000_000n, blue: "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb", preLiquidationFactory: "0x6ff33615e792e35ed1026ea7caccf42d9bf83476", chainlinkOracleFactory: "0x3a7bb36ee3f3ee32a60e9f2b33c1e5f2e83ad766", adaptiveCurveIrm: "0x870ac11d48b15db9a138cf899d20f13f79ba00bc" },
  8453: { name: "base", rpc: "https://base-rpc.publicnode.com", archiveRpc: "https://base.drpc.org", maxLogSpan: 50_000n, blue: "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb", preLiquidationFactory: "0x8cd16b62e170ee0ba83d80e1f80e6085367e2aef", chainlinkOracleFactory: "0x2dc205f24bcb6b311e5cdf0745b0741648aebd3d", adaptiveCurveIrm: "0x46415998764c29ab2a25cbea6254146d50d22687" },
  42161: { name: "arbitrum", rpc: "https://arbitrum-one-rpc.publicnode.com", archiveRpc: "https://arbitrum.drpc.org", maxLogSpan: 50_000n, blue: "0x6c247b1f6182318877311737bac0844baa518f5e", preLiquidationFactory: "0x635c31b5df1f7efbcbc07e302335ef4230758e3d", chainlinkOracleFactory: "0x98ce5d183dc0c176f54d37162f87e7ed7f2e41b5", adaptiveCurveIrm: "0x66f30587fb8d4206918deb78eca7d5ebbafd06da" },
  10: { name: "optimism", rpc: "https://optimism-rpc.publicnode.com", maxLogSpan: 50_000n, blue: "0xce95afbb8ea029495c66020883f87aae8864af92", preLiquidationFactory: "0x3d05c01ee8e97361b9e19d172128255eae5f98b9", chainlinkOracleFactory: "0x1ec408d4131686f727f3fd6245cf85bc5c9dad70", adaptiveCurveIrm: "0x8cd70a8f399428456b29546bc5dbe10ab6a06ef6" },
  130: { name: "unichain", rpc: "https://unichain-rpc.publicnode.com", maxLogSpan: 50_000n, blue: "0x8f5ae9cddb9f68de460c77730b018ae7e04a140a", preLiquidationFactory: "0xb04e4d3d59ee47ca9ba192707af13a7d02969911", chainlinkOracleFactory: "0x43269546e1d586a1f7200a0ac07e26f9631f7539", adaptiveCurveIrm: "0x9a6061d51743b31d2c3be75d83781fa423f53f0e" },
  480: { name: "worldchain", rpc: "https://worldchain-mainnet.g.alchemy.com/public", maxLogSpan: 10_000n, blue: "0xe741bc7c34758b4cae05062794e8ae24978af432", preLiquidationFactory: "0xe3ce2051a24e58dbfc0efbe4c2d9e89c5eae4695", chainlinkOracleFactory: "0xd706690ba1fe26b70c4ad89e60ff62ceb3a2ed02", adaptiveCurveIrm: "0x34e99d604751a72cf8d0cfdf87069292d82de472" },
  999: { name: "hyperevm", rpc: "https://rpc.hyperliquid.xyz/evm", maxLogSpan: 1_000n, blue: "0x68e37de8d93d3496ae143f2e900490f6280c57cd", preLiquidationFactory: "0x1b6782ac7a859503ce953fbf4736311cc335b8f0", chainlinkOracleFactory: "0xeb476f124fad625178759d13557a72394a6f9af5", adaptiveCurveIrm: "0xd4a426f010986dcad727e8dd6eed44ca4a9b7483" },
});
export const marketsSupported = (chainId) => Array.isArray(TOKEN_ANCHORS[chainId]) && TOKEN_ANCHORS[chainId].length > 0;

export const F = Object.freeze({
  owner: defineFn("owner()", [], ["address"]),
  isIrmEnabled: defineFn("isIrmEnabled(address)", ["address"], ["bool"]),
  isAuthorized: defineFn("isAuthorized(address,address)", ["address", "address"], ["bool"]),
  idToMarketParams: defineFn("idToMarketParams(bytes32)", ["bytes32"], ["address", "address", "address", "address", "uint256"]),
  market: defineFn("market(bytes32)", ["bytes32"], ["uint128", "uint128", "uint128", "uint128", "uint128", "uint128"]),
  factoryMorpho: defineFn("MORPHO()", [], ["address"]),
  isPreLiquidation: defineFn("isPreLiquidation(address)", ["address"], ["bool"]),
  plId: defineFn("ID()", [], ["bytes32"]),
  plParams: defineFn("preLiquidationParams()", [], ["uint256", "uint256", "uint256", "uint256", "uint256", "address"]),
  isOracle: defineFn("isMorphoChainlinkOracleV2(address)", ["address"], ["bool"]),
  price: defineFn("price()", [], ["uint256"]),
});
export const CREATE_PRELIQ_TOPIC = eventTopic("CreatePreLiquidation(address,bytes32,(uint256,uint256,uint256,uint256,uint256,address))");
export const SET_AUTHORIZATION_TOPIC = eventTopic("SetAuthorization(address,address,address,bool)");

const hexToBuf = (h) => Buffer.from(String(h).slice(2), "hex");
const word = (data, i) => `0x${String(data).slice(2 + 64 * i, 2 + 64 * (i + 1))}`;
const wordAddr = (w) => `0x${String(w).slice(-40)}`.toLowerCase();
const topicAddr = (t) => lc(`0x${String(t).slice(26)}`);
const padTopic = (a) => `0x${"0".repeat(24)}${lc(a).slice(2)}`;

/** Morpho Blue market id: keccak256(abi.encode(loanToken, collateralToken, oracle, irm, lltv)). */
export function morphoMarketId([loanToken, collateralToken, oracle, irm, lltv]) {
  return keccak256(hexToBuf(abiEncode(["address", "address", "address", "address", "uint256"], [loanToken, collateralToken, oracle, irm, lltv])));
}

/** Decode one CreatePreLiquidation log (topic1 = preLiquidation; data = id + the 6-word static params struct). */
export function decodeCreatePreLiquidation(log) {
  const t = log?.topics;
  if (!Array.isArray(t) || t.length !== 2 || lc(t[0]) !== CREATE_PRELIQ_TOPIC || !/^0x[0-9a-fA-F]{448}$/.test(String(log.data))) throw new Error("malformed CreatePreLiquidation log");
  return {
    preLiquidation: topicAddr(t[1]),
    marketId: lc(word(log.data, 0)),
    params: [1, 2, 3, 4, 5].map((i) => BigInt(word(log.data, i))).concat([wordAddr(word(log.data, 6))]),
    blockNumber: Number(quantityToBig(log.blockNumber, "log.blockNumber")),
    txHash: lc(log.transactionHash),
  };
}

/** A read-only reader for one chain pinned to head - confirmations (eth_getLogs allowed: the hidden-edges client). */
export async function openMorphoReader(chainId, url, { fetchImpl = globalThis.fetch, confirmations = 5, timeoutMs = 30_000, archiveUrl = null } = {}) {
  const rpc = makeRpc(url, { fetchImpl: genericFetch(fetchImpl), timeoutMs, retries: 3, retryDelayMs: 800 });
  // Historical eth_getCode only (the log-scan lower bound): many public endpoints serve no archive state.
  const archive = archiveUrl ? makeRpc(archiveUrl, { fetchImpl: genericFetch(fetchImpl), timeoutMs, retries: 3, retryDelayMs: 800 }) : null;
  if (archive && quantityToBig(await archive.call("eth_chainId", []), "eth_chainId") !== BigInt(chainId)) throw new Error(`archive RPC for chain ${chainId} answered another chain`);
  const got = quantityToBig(await rpc.call("eth_chainId", []), "eth_chainId");
  if (got !== BigInt(chainId)) throw new Error(`RPC for chain ${chainId} answered chain ${got}`);
  const head = quantityToBig(await rpc.call("eth_blockNumber", []), "eth_blockNumber");
  const blockNumber = head - BigInt(confirmations);
  const blockTag = toQuantity(blockNumber);
  const block = await rpc.call("eth_getBlockByNumber", [blockTag, false]);
  if (!block || typeof block.hash !== "string") throw new Error(`chain ${chainId}: block ${blockNumber} unreadable`);
  const timestampS = Number(quantityToBig(block.timestamp, "timestamp"));
  const r = {
    chainId, rpc, archive, archiveUrl, blockNumber: Number(blockNumber), blockTag, blockHash: block.hash, timestampS, verifiedOn: new Date(timestampS * 1000).toISOString().slice(0, 10),
    async code(address, tag = blockTag) {
      const c = await rpc.call("eth_getCode", [address, tag]);
      return typeof c === "string" && c.length > 2;
    },
    async tryCall(to, fn, args = []) {
      try {
        const ret = await rpc.call("eth_call", [{ to, data: fn.data(args) }, blockTag]);
        if (typeof ret !== "string" || ret === "0x") return { ok: false, value: null };
        return { ok: true, value: fn.decode(ret) };
      } catch {
        return { ok: false, value: null };
      }
    },
    async call(to, fn, args = []) {
      const x = await r.tryCall(to, fn, args);
      if (!x.ok) throw new Error(`chain ${chainId}: ${fn.sig} on ${to} failed at block ${blockNumber}`);
      return x.value;
    },
    /** Many reads at the pinned block through Multicall3 (each may fail on its own): [{ ok, value }]. */
    async many(items) {
      if (!items.length) return [];
      const raw = await multicall3(rpc, items.map((it) => ({ target: it.to, callData: it.fn.data(it.args ?? []) })), { blockTag, chunkSize: 100, concurrency: 2 });
      return raw.map((x, i) => {
        if (!x.success) return { ok: false, value: null };
        try {
          return { ok: true, value: items[i].fn.decode(x.returnData) };
        } catch {
          return { ok: false, value: null };
        }
      });
    },
    async symbol(token) {
      const s = await r.tryCall(token, FN.symbol);
      if (s.ok) return s.value[0];
      const b = await r.tryCall(token, FN.symbolBytes32);
      return b.ok ? Buffer.from(b.value[0].slice(2), "hex").toString("utf8").replace(/\0+$/, "") : null;
    },
  };
  return r;
}

/** The first block at which `address` has code (binary search; needs historical eth_getCode). */
export async function firstBlockWithCode(r, address) {
  if (!(await r.code(address))) throw new Error(`chain ${r.chainId}: ${address} has no code at the pinned block`);
  const src = r.archive ?? r.rpc;
  const hasCode = async (n) => {
    const c = await src.call("eth_getCode", [address, toQuantity(n)]);
    return typeof c === "string" && c.length > 2;
  };
  if (!(await hasCode(BigInt(r.blockNumber)))) throw new Error(`chain ${r.chainId}: the archive RPC sees no code for ${address} at the pinned block`);
  let lo = 0n;
  let hi = BigInt(r.blockNumber);
  while (lo < hi) {
    const mid = (lo + hi) / 2n;
    if (await hasCode(mid)) hi = mid;
    else lo = mid + 1n;
  }
  return lo;
}

/** eth_getLogs over [from, to] in windows of at most `span` blocks, halving on a refusal (never below 500). */
export async function getLogsChunked(r, filter, from, to, { span, concurrency = 4, log = () => {} } = {}) {
  let width = BigInt(span);
  const out = [];
  let cursor = from;
  while (cursor <= to) {
    const windows = [];
    for (let k = 0; k < concurrency && cursor <= to; k++) {
      const end = cursor + width - 1n > to ? to : cursor + width - 1n;
      windows.push([cursor, end]);
      cursor = end + 1n;
    }
    try {
      const got = await Promise.all(windows.map(([a, b]) => r.rpc.call("eth_getLogs", [{ ...filter, fromBlock: toQuantity(a), toBlock: toQuantity(b) }])));
      for (const g of got) {
        if (!Array.isArray(g)) throw new Error("eth_getLogs did not return an array");
        out.push(...g);
      }
    } catch (e) {
      if (width <= 500n) throw e;
      width /= 2n;
      cursor = windows[0][0];
      log(`chain ${r.chainId}: eth_getLogs refused (${String(e?.message ?? e).slice(0, 80)}); window -> ${width}`);
    }
  }
  return out;
}

/**
 * Every bytes32 in the provenance (market ids, excluded or kept, and transaction hashes) is written as bare hex (no 0x):
 * the repo secret audit (apex/security_audit.py hex64_key) treats every 0x + 64-hex literal in a bot folder as a possible
 * key. Only the files the bot reads (the markets file, the owner book) carry 0x market ids, and each is exempt only by
 * exact value in the file that lists it, from reviewed_public_ids.json (reviewedPublicIds).
 */
export const bareHex = (h) => String(h).toLowerCase().replace(/^0x/, "");
const pct = (a, b) => (b === 0n ? 0n : ((a > b ? a - b : b - a) * 10_000n) / b);
const usdWhole = (raw, decimals) => raw / 10n ** BigInt(decimals);

/** Verify one chain's Morpho deployment at the pinned block; returns the ledger rows (throws on any mismatch). */
export async function verifyMorphoDeployment(r, c) {
  const rows = [];
  const add = (row) => rows.push({ chainId: r.chainId, blockNumber: r.blockNumber, verifiedOn: r.verifiedOn, ...row });
  for (const [k, a] of [["blue", c.blue], ["preLiquidationFactory", c.preLiquidationFactory], ["chainlinkOracleFactory", c.chainlinkOracleFactory], ["adaptiveCurveIrm", c.adaptiveCurveIrm]]) {
    if (!(await r.code(a))) throw new Error(`chain ${r.chainId}: ${k} ${a} has no code`);
  }
  const owner = lc((await r.call(c.blue, F.owner))[0]);
  if (!isAddress(owner)) throw new Error(`chain ${r.chainId}: Morpho.owner() is the zero address`);
  if ((await r.call(c.blue, F.isIrmEnabled, [c.adaptiveCurveIrm]))[0] !== true) throw new Error(`chain ${r.chainId}: Morpho.isIrmEnabled(adaptiveCurveIrm) is false`);
  if (lc((await r.call(c.preLiquidationFactory, F.factoryMorpho))[0]) !== c.blue) throw new Error(`chain ${r.chainId}: PreLiquidationFactory.MORPHO() is not Morpho`);
  const src = `morpho-org/sdks packages/morpho-ts/src/addresses.ts (${MORPHO_SDK_ADDRESSES})`;
  add({ address: c.blue, role: "morpho-blue (MORPHO_BLUE)", source: `${src} \`blue\``, checks: ["code", `owner()=${owner}`, "isIrmEnabled(adaptiveCurveIrm)=true", "PreLiquidationFactory.MORPHO()=self"] });
  add({ address: c.preLiquidationFactory, role: "morpho-preliquidation-factory", source: `${src} \`preLiquidationFactory\``, checks: ["code", "MORPHO()=MORPHO_BLUE"] });
  add({ address: c.chainlinkOracleFactory, role: "morpho-chainlink-oracle-v2-factory", source: `${src} \`chainlinkOracleFactory\``, checks: ["code"] });
  add({ address: c.adaptiveCurveIrm, role: "morpho-adaptive-curve-irm", source: `${src} \`adaptiveCurveIrm\``, checks: ["code", "Morpho.isIrmEnabled()=true"] });
  return rows;
}

async function verifyLoanAnchors(r, chainId, { uniswap, coingecko }) {
  const out = new Map();
  for (const t of TOKEN_ANCHORS[chainId] ?? []) {
    const lists = [];
    if (t.lists.includes("uniswap") && tokenListHas(uniswap, chainId, t.address, [t.symbol])) lists.push("uniswap");
    if (t.lists.includes("coingecko") && tokenListHas(coingecko, chainId, t.address, [t.symbol])) lists.push("coingecko");
    if (!lists.length) continue;
    if (!(await r.code(t.address))) continue;
    const sym = await r.symbol(t.address);
    const dec = await r.tryCall(t.address, FN.decimals);
    const okSym = [t.symbol, ...(t.onChainSymbols ?? [])].includes(sym);
    if (!okSym || !dec.ok || Number(dec.value[0]) !== t.decimals) continue;
    out.set(lc(t.address), { symbol: t.symbol, decimals: t.decimals, lists });
  }
  return out;
}

/**
 * Discover and verify one chain's PreLiquidation market rows. Returns { rows, addresses, excluded, ownerBook, stats }.
 */
export async function generateMorphoChain(r, c, { minSupplyUsd = DEFAULT_MIN_SUPPLY_USD, minBorrowUsd = DEFAULT_MIN_BORROW_USD, fetchImpl = globalThis.fetch, log = () => {}, scanMarkets = true } = {}) {
  const chainId = r.chainId;
  const addresses = await verifyMorphoDeployment(r, c);
  const add = (row) => addresses.push({ chainId, blockNumber: r.blockNumber, verifiedOn: r.verifiedOn, ...row, address: lc(row.address) });
  const excluded = [];
  const exclude = (what, address, reason, extra = {}) => excluded.push({ chainId, what, address: lc(address), reason, ...extra });
  if (!scanMarkets) {
    const note = marketsSupported(chainId)
      ? "MORPHO_BLUE verified only; markets not scanned (needs an archive eth_getLogs RPC: --chains <id> --rpc-<id> <url>)"
      : "MORPHO_BLUE verified only; no USD-stablecoin loan-token allowlist (TOKEN_ANCHORS) for this chain, so no market rows";
    return { rows: [], addresses, excluded, ownerBook: null, stats: { marketsSupported: marketsSupported(chainId), marketsScanned: false, note } };
  }
  if (!marketsSupported(chainId)) return { rows: [], addresses, excluded, ownerBook: null, stats: { marketsSupported: false, marketsScanned: false, note: "no USD-stablecoin loan-token allowlist (TOKEN_ANCHORS) for this chain" } };

  const [uniswap, coingecko] = await Promise.all([fetchJson(SOURCES.uniswapTokenList, { fetchImpl }), fetchJson(SOURCES.coingeckoTokenList(chainId), { fetchImpl })]);
  const anchors = await verifyLoanAnchors(r, chainId, { uniswap, coingecko });
  log(`chain ${chainId}: ${anchors.size} loan-token anchors verified`);

  const deployBlock = await firstBlockWithCode(r, c.preLiquidationFactory);
  log(`chain ${chainId}: PreLiquidationFactory first code at block ${deployBlock} (eth_getCode via ${r.archiveUrl ? new URL(r.archiveUrl).host : "the main RPC"}); scanning to ${r.blockNumber}`);
  const pinned = BigInt(r.blockNumber);
  const createLogs = await getLogsChunked(r, { address: c.preLiquidationFactory, topics: [CREATE_PRELIQ_TOPIC] }, deployBlock, pinned, { span: c.maxLogSpan, log });
  const created = createLogs.map(decodeCreatePreLiquidation);
  log(`chain ${chainId}: ${created.length} CreatePreLiquidation log(s)`);

  // Opt-ins: SetAuthorization(caller, authorizer, authorized = pl, newIsAuthorized), latest event per (authorizer, pl).
  const pls = [...new Set(created.map((x) => x.preLiquidation))];
  const authLogs = [];
  for (let i = 0; i < pls.length; i += 32) {
    authLogs.push(...await getLogsChunked(r, { address: c.blue, topics: [SET_AUTHORIZATION_TOPIC, null, null, pls.slice(i, i + 32).map(padTopic)] }, deployBlock, pinned, { span: c.maxLogSpan, log }));
  }
  const pairs = new Set(authLogs.map((l) => `${topicAddr(l.topics[2])}|${topicAddr(l.topics[3])}`));
  const pairList = [...pairs].map((p) => p.split("|"));
  const authRes = await r.many(pairList.map(([authorizer, pl]) => ({ to: c.blue, fn: F.isAuthorized, args: [authorizer, pl] })));
  const optIns = new Map(pls.map((p) => [p, 0]));
  pairList.forEach(([, pl], i) => {
    if (authRes[i].ok && authRes[i].value[0] === true) optIns.set(pl, (optIns.get(pl) ?? 0) + 1);
  });

  const candidates = [];
  const marketCache = new Map();
  const oracleCache = new Map();
  const oracleOk = async (oracle) => {
    if (!oracleCache.has(oracle)) {
      oracleCache.set(oracle, (async () => {
        if (!(await r.code(oracle))) return { ok: false, why: "no code" };
        const f = await r.tryCall(c.chainlinkOracleFactory, F.isOracle, [oracle]);
        if (!f.ok || f.value[0] !== true) return { ok: false, why: "not a MorphoChainlinkOracleV2 of the chain's factory" };
        const p = await r.tryCall(oracle, F.price);
        if (!p.ok || p.value[0] <= 0n) return { ok: false, why: "price() unreadable or 0" };
        return { ok: true, price: p.value[0] };
      })());
    }
    return oracleCache.get(oracle);
  };
  for (const x of created.sort((a, b) => a.blockNumber - b.blockNumber || (a.preLiquidation < b.preLiquidation ? -1 : 1))) {
    const pl = x.preLiquidation;
    const what = `PreLiquidation for market ${bareHex(x.marketId)}`;
    const [isPl, plMorpho, plId, plParams] = await Promise.all([
      r.tryCall(c.preLiquidationFactory, F.isPreLiquidation, [pl]), r.tryCall(pl, F.factoryMorpho), r.tryCall(pl, F.plId), r.tryCall(pl, F.plParams),
    ]);
    if (!isPl.ok || isPl.value[0] !== true) { exclude(what, pl, "factory.isPreLiquidation() is not true"); continue; }
    if (!plMorpho.ok || lc(plMorpho.value[0]) !== c.blue) { exclude(what, pl, "MORPHO() is not MORPHO_BLUE"); continue; }
    if (!plId.ok || lc(plId.value[0]) !== x.marketId) { exclude(what, pl, "ID() does not match the creation log"); continue; }
    const params = plParams.ok ? [...plParams.value.slice(0, 5), lc(plParams.value[5])] : null;
    if (!params || params.some((v, i) => (i < 5 ? v !== x.params[i] : v !== x.params[5]))) { exclude(what, pl, "preLiquidationParams() does not match the creation log"); continue; }
    if (!marketCache.has(x.marketId)) {
      marketCache.set(x.marketId, (async () => {
        const mp = await r.tryCall(c.blue, F.idToMarketParams, [x.marketId]);
        const mk = await r.tryCall(c.blue, F.market, [x.marketId]);
        if (!mp.ok || !mk.ok) return { why: "idToMarketParams() / market() unreadable" };
        const p = [lc(mp.value[0]), lc(mp.value[1]), lc(mp.value[2]), lc(mp.value[3]), mp.value[4]];
        if (lc(morphoMarketId(p)) !== x.marketId) return { why: "keccak256(abi.encode(idToMarketParams(id))) != id" };
        return { params: p, market: mk.value };
      })());
    }
    const m = await marketCache.get(x.marketId);
    if (m.why) { exclude(what, pl, m.why); continue; }
    const [loanToken, collateralToken, oracle, irm, lltv] = m.params;
    const [totalSupplyAssets, , totalBorrowAssets, , lastUpdate] = m.market;
    const anchor = anchors.get(loanToken);
    const ctx = { marketId: bareHex(x.marketId), loanToken, collateralToken };
    if (irm !== c.adaptiveCurveIrm) { exclude(what, pl, `market IRM ${irm} is not the AdaptiveCurveIRM the bot models`, ctx); continue; }
    if (!(x.params[0] < lltv)) { exclude(what, pl, "preLltv is not below the market lltv", ctx); continue; }
    if (!anchor) { exclude(what, pl, "loan token is not on the USD-stablecoin allowlist (TOKEN_ANCHORS): loanPriceUsd would be a guess", ctx); continue; }
    const supplyUsd = usdWhole(totalSupplyAssets, anchor.decimals);
    const borrowUsd = usdWhole(totalBorrowAssets, anchor.decimals);
    if (supplyUsd < minSupplyUsd || borrowUsd < minBorrowUsd) { exclude(what, pl, `liquidity below the floor: supply ${supplyUsd} / borrow ${borrowUsd} USD (floors ${minSupplyUsd} / ${minBorrowUsd})`, ctx); continue; }
    const [mo, po] = [await oracleOk(oracle), await oracleOk(x.params[5])];
    if (!mo.ok) { exclude(what, pl, `market oracle ${oracle}: ${mo.why}`, ctx); continue; }
    if (!po.ok) { exclude(what, pl, `PreLiquidation oracle ${x.params[5]}: ${po.why}`, ctx); continue; }
    const div = pct(po.price, mo.price);
    if (div > MAX_ORACLE_DIVERGENCE_BPS) { exclude(what, pl, `PreLiquidation oracle price is ${div} bps from the market oracle (max ${MAX_ORACLE_DIVERGENCE_BPS})`, ctx); continue; }
    const optedIn = optIns.get(pl) ?? 0;
    if (optedIn < 1) { exclude(what, pl, "no borrower currently authorizes this PreLiquidation contract (Morpho.isAuthorized)", ctx); continue; }
    const collSym = (await r.symbol(collateralToken)) ?? "?";
    candidates.push({ ...x, loanToken, collateralToken, oracle, lltv, anchor, collSym, supplyUsd, borrowUsd, optedIn, lastUpdate, oraclePrice: mo.price, plOraclePrice: po.price });
  }

  // One PreLiquidation contract per market (market-only rows): the one most borrowers currently opt into.
  const byMarket = new Map();
  for (const cd of candidates) (byMarket.get(cd.marketId) ?? byMarket.set(cd.marketId, []).get(cd.marketId)).push(cd);
  const rows = [];
  const ownerBook = { chains: { [chainId]: { tokens: {} } }, morphoMarkets: {} };
  for (const [marketId, list] of [...byMarket].sort()) {
    list.sort((a, b) => b.optedIn - a.optedIn || a.blockNumber - b.blockNumber);
    const [best, ...rest] = list;
    for (const o of rest) exclude(`PreLiquidation for market ${bareHex(marketId)}`, o.preLiquidation, `another PreLiquidation contract on this market has more current opt-ins (${best.optedIn} vs ${o.optedIn}); the market-only row takes one`, { marketId: bareHex(marketId) });
    const label = `morpho-${c.name}-${best.anchor.symbol}-${best.collSym}`.replace(/[^A-Za-z0-9_.:/-]/g, "").slice(0, 80) + `-${marketId.slice(2, 8)}`;
    rows.push({ marketId, preLiquidation: best.preLiquidation, loanPriceUsd: "1", label });
    add({
      address: best.preLiquidation, role: "morpho-preliquidation", usedBy: [label], marketId: bareHex(marketId),
      source: `PreLiquidationFactory ${c.preLiquidationFactory} CreatePreLiquidation log (block ${best.blockNumber}, tx ${bareHex(best.txHash)})`,
      checks: ["code", "factory.isPreLiquidation()=true", "MORPHO()=MORPHO_BLUE", "ID()=marketId", `preLiquidationParams()=log (preLltv ${best.params[0]}, preLCF ${best.params[1]}..${best.params[2]}, preLIF ${best.params[3]}..${best.params[4]})`, `preLltv < lltv ${best.lltv}`,
        `market: keccak256(abi.encode(idToMarketParams))=${bareHex(marketId)}, irm=AdaptiveCurveIRM`, `market(id): totalSupplyAssets=${best.supplyUsd} USD, totalBorrowAssets=${best.borrowUsd} USD (${best.anchor.symbol} at 1)`, `current opt-ins (Morpho.isAuthorized)=${best.optedIn}`],
    });
    add({ address: best.oracle, role: "morpho-market-oracle", usedBy: [label], source: "Morpho.idToMarketParams(marketId).oracle", checks: ["code", "chainlinkOracleFactory.isMorphoChainlinkOracleV2()=true", `price()=${best.oraclePrice}`] });
    if (best.params[5] !== best.oracle) {
      add({ address: best.params[5], role: "morpho-preliquidation-oracle", usedBy: [label], source: `PreLiquidation(${best.preLiquidation}).preLiquidationParams().preLiquidationOracle`, checks: ["code", "chainlinkOracleFactory.isMorphoChainlinkOracleV2()=true", `price()=${best.plOraclePrice} (within ${MAX_ORACLE_DIVERGENCE_BPS} bps of the market oracle)`] });
    }
    add({
      address: best.loanToken, role: "morpho-loan-token", usedBy: [label],
      source: `Morpho.idToMarketParams(marketId).loanToken; on the allowlist: TOKEN_ANCHORS ${best.anchor.symbol} (${best.anchor.lists.join(" + ")} token list)`,
      checks: ["code", `symbol()=${best.anchor.symbol}`, `decimals()=${best.anchor.decimals}`],
    });
    add({ address: best.collateralToken, role: "morpho-collateral-token", usedBy: [label], source: "Morpho.idToMarketParams(marketId).collateralToken", checks: [`symbol()=${best.collSym}`] });
    ownerBook.chains[chainId].tokens[best.anchor.symbol] = { address: best.loanToken, decimals: best.anchor.decimals, priceUsd: "1" };
    ownerBook.morphoMarkets[marketId] = { chainId, loanToken: best.loanToken, collateralToken: best.collateralToken };
  }
  // dedupe the ledger (one token / oracle can serve several markets): merge usedBy
  const merged = new Map();
  for (const a of addresses) {
    const k = `${a.chainId}|${a.address}|${a.role}`;
    if (!merged.has(k)) merged.set(k, { ...a, ...(a.usedBy ? { usedBy: [...a.usedBy] } : {}) });
    else if (a.usedBy) merged.get(k).usedBy = [...new Set([...(merged.get(k).usedBy ?? []), ...a.usedBy])].sort();
  }
  rows.sort((a, b) => (a.label < b.label ? -1 : 1));
  return {
    rows, addresses: [...merged.values()], excluded, ownerBook,
    stats: { marketsSupported: true, marketsScanned: true, logScanFrom: `PreLiquidationFactory first block with code (binary search on eth_getCode via ${r.archiveUrl ? new URL(r.archiveUrl).host : "the main RPC"})`, preLiquidationFactoryFirstBlock: Number(deployBlock), createPreLiquidationLogs: created.length, setAuthorizationLogs: authLogs.length, loanAnchors: anchors.size, candidates: candidates.length },
  };
}

export const OWNER_ASKS = Object.freeze([
  "Trade vs watch: market-only rows are scan targets. Disarmed, nothing executes. Armed, only a market with an owner route in HIDDEN_EDGES_MORPHO_ROUTES_JSON can execute (executeMorphoPreLiq on this bot's own V3 executor, on-chain minProfit). Remove a row to stop scanning a market.",
  "Routes: draft them with scripts/generate_bot_routes.mjs --bot evm_hidden_edges_bot --owner-book <a copy of morpho_owner_book.markets.json> from READY plans in the bot's events.jsonl. The book carries the on-chain loan / collateral tokens and loan-token decimals; add per market `unwindFee` (the collateral -> loan Uniswap V3 fee tier you trust), per chain `minProfit.<loanToken>` (raw loan units), the router / flash settings, and review every draft before pasting.",
  "Borrowers: none are listed. Set HIDDEN_EDGES_MORPHO_INDEX_PATH (+ HIDDEN_EDGES_MORPHO_INDEX_START_BLOCK or per-market start blocks) for the durable index, or rely on Borrow-log discovery (MORPHO_DISCOVERY_BLOCKS, on by default, one day of blocks).",
  "Base (8453) / Arbitrum (42161) markets: MORPHO_BLUE is verified, but their market files need an archive RPC that serves years of eth_getLogs (no key-free endpoint did on 2026-12-07). Run: node evm_hidden_edges_bot/targets/generate_morpho_targets.mjs --chains 1,8453 --rpc-8453 <archive url> (the key stays in your shell, never in a file), then point that chain's bot instance (MORPHO_CHAIN_ID=8453, MORPHO_BLOCK_TIME_MS=2000) at morpho_markets_8453.json.",
  "Floors: market supply >= 100,000 USD and borrow >= 50,000 USD (USD stablecoin loan tokens at 1); --min-supply-usd / --min-borrow-usd change them.",
  "Loan tokens: only the USD stablecoins of TOKEN_ANCHORS (loanPriceUsd \"1\"). WETH / wstETH / cbBTC loan markets are left out because the bot's row needs a static loanPriceUsd; scanning them needs a live loan price first.",
  "Pre-liquidation is marked deprecated in morpho-org/sdks (\"will be removed in the next major\"); the contracts stay on chain, but new opt-ins may slow. Regenerate before arming and watch the opt-in counts in this file.",
]);

export function renderOutputs(perChain) {
  const files = [];
  const provenance = {
    schema: GENERATOR_SCHEMA,
    bot: "evm_hidden_edges_bot",
    envVar: "MORPHO_BLUE + MORPHO_TARGETS_FILE (one chain per bot instance: MORPHO_CHAIN_ID)",
    regenerate: REGEN_COMMAND,
    bytes32Format: `every market id and tx hash here is bare hex; the market ids of the files the bot reads are 0x-prefixed, each listed for its file in ${REVIEWED_IDS_FILE} (apex/security_audit.py REVIEWED_PUBLIC_ID_LISTS)`,
    sources: { addresses: MORPHO_SDK_ADDRESSES, tokenLists: [SOURCES.uniswapTokenList, "CoinGecko per-chain token list"] },
    chains: {},
    addresses: [],
    excluded: [],
    ownerAsks: OWNER_ASKS,
  };
  const book = { chains: {}, morphoMarkets: {} };
  for (const res of perChain) {
    const { chainId, chain } = res;
    // A chain with no qualifying market gets no file: the bot's loader refuses an empty targets array.
    const file = res.rows.length ? marketsFileName(chainId) : null;
    provenance.chains[chainId] = { chainName: chain.name, blockNumber: res.blockNumber, verifiedOn: res.verifiedOn, morphoBlue: chain.blue, file, rows: res.rows.length, ...res.stats };
    provenance.addresses.push(...res.addresses);
    provenance.excluded.push(...res.excluded);
    if (file) {
      const data = { chainId, morphoBlue: chain.blue, targets: res.rows };
      parseTargets(data, { chainId, morpho: chain.blue }); // the bot's own loader must accept what is written
      files.push({ name: file, text: stableJson(data) });
    }
    if (res.ownerBook) {
      Object.assign(book.chains, res.ownerBook.chains);
      Object.assign(book.morphoMarkets, res.ownerBook.morphoMarkets);
    }
  }
  provenance.counts = { chains: perChain.length, rows: perChain.reduce((n, x) => n + x.rows.length, 0), addresses: provenance.addresses.length, excluded: provenance.excluded.length };
  files.push({ name: PROVENANCE_FILE, text: stableJson(provenance) });
  files.push({ name: OWNER_BOOK_FILE, text: stableJson(book) });
  files.push({ name: REVIEWED_IDS_FILE, text: stableJson(reviewedPublicIds(files)) });
  return files;
}

const FULL_ID_RE = /0x[0-9a-f]{64}/gi;
const HEX64_RUN_RE = /(?:0[xX])?[0-9a-fA-F]{64,}/g;

/**
 * The reviewed exact-value id list (`reviewed_public_ids.json`, schema apex.reviewed_public_ids.v1) for rendered
 * `files` ([{ name, text }]): per file that holds a 0x + 64-hex value, its sorted unique lowercase ids. The audit treats
 * a covered file as closed (every 64+ hex run there must be one of its listed 0x ids), so this refuses a covered file
 * with any other hex run, and refuses a provenance that holds a 0x id (it must stay bare hex and uncovered).
 */
export function reviewedPublicIds(files) {
  const out = {};
  for (const { name, text } of [...files].sort((x, y) => (x.name < y.name ? -1 : x.name > y.name ? 1 : 0))) {
    if (name === REVIEWED_IDS_FILE) continue;
    const ids = [...new Set((String(text).match(FULL_ID_RE) ?? []).map((h) => h.toLowerCase()))].sort();
    if (!ids.length) continue;
    if (name === PROVENANCE_FILE) throw new Error(`${name}: a 0x + 64-hex value; its bytes32 must be bare hex`);
    for (const run of String(text).match(HEX64_RUN_RE) ?? []) {
      if (!(run.length === 66 && run.startsWith("0x") && ids.includes(run.toLowerCase()))) throw new Error(`${name}: a 64+ hex run that is not a 0x id`);
      if (run !== run.toLowerCase()) throw new Error(`${name}: an id is not lowercase`);
    }
    out[repoPathOf(name)] = ids;
  }
  if (!Object.keys(out).length) throw new Error("no file holds a 0x id: nothing to list");
  return { schema: REVIEWED_IDS_SCHEMA, generator: repoPathOf("generate_morpho_targets.mjs"), files: out };
}

export async function runCli(argv, { log = (s) => process.stdout.write(`${s}\n`), fetchImpl = globalThis.fetch } = {}) {
  const known = new Set(["chains", "verify-chains", "out", "min-supply-usd", "min-borrow-usd", ...Object.keys(MORPHO_CHAINS).flatMap((id) => [`rpc-${id}`, `archive-rpc-${id}`])]);
  const flags = parseFlags(argv, known);
  if (flags.help) {
    log(`usage: ${REGEN_COMMAND} [--chains 1] [--verify-chains 8453,42161,10,130,480,999] [--rpc-<chainId> URL] [--archive-rpc-<chainId> URL] [--min-supply-usd N] [--min-borrow-usd N] [--out DIR]  (read-only; public key-free RPCs by default)`);
    return 0;
  }
  const list = (v) => String(v).split(",").map((s) => Number(s.trim())).filter(Boolean);
  const scanIds = list(flags.chains ?? DEFAULT_CHAINS.join(","));
  const verifyIds = list(flags["verify-chains"] ?? DEFAULT_VERIFY_CHAINS.join(",")).filter((id) => !scanIds.includes(id));
  const chainIds = [...scanIds, ...verifyIds];
  for (const id of chainIds) if (!MORPHO_CHAINS[id]) throw new Error(`chain ${id} has no Morpho deployment entry`);
  const minSupplyUsd = BigInt(flags["min-supply-usd"] ?? DEFAULT_MIN_SUPPLY_USD);
  const minBorrowUsd = BigInt(flags["min-borrow-usd"] ?? DEFAULT_MIN_BORROW_USD);
  const perChain = await mapLimit(chainIds, 2, async (chainId) => {
    const chain = MORPHO_CHAINS[chainId];
    const scanMarkets = scanIds.includes(chainId);
    const r = await openMorphoReader(chainId, flags[`rpc-${chainId}`] ?? chain.rpc, { fetchImpl, archiveUrl: scanMarkets ? flags[`archive-rpc-${chainId}`] ?? chain.archiveRpc ?? null : null });
    log(`chain ${chainId}: pinned block ${r.blockNumber} (${r.verifiedOn})`);
    const res = await generateMorphoChain(r, chain, { minSupplyUsd, minBorrowUsd, fetchImpl, log, scanMarkets });
    log(`chain ${chainId}: ${res.rows.length} market row(s), ${res.excluded.length} excluded`);
    return { chainId, chain, blockNumber: r.blockNumber, verifiedOn: r.verifiedOn, ...res };
  });
  const written = writeOutputs(flags.out ? path.resolve(flags.out) : SCRIPT_DIR, renderOutputs(perChain));
  log(`wrote ${written.length} file(s)`);
  return 0;
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href;
if (isMain) {
  runCli(process.argv.slice(2)).then((code) => {
    process.exitCode = code;
  }, (err) => {
    process.stderr.write(`generate_morpho_targets: ${err?.message ?? err}\n`);
    process.exitCode = 1;
  });
}

/**
 * APEX MEV kit v2.1 — Morpho Blue liquidation scanner (HyperEVM chain 999), driven by keeper_engine.mjs.
 *
 * Design: research F (docs/research/mev/F_morpho_liquidation_map.md, section 8). Pure Morpho Blue math plus an I/O
 * shell. Read-only: no keys, no signing; the keeper prices every plan on the (virtual) executor, bids, and sends through
 * its single maybeExecute / breaker path.
 *
 *   index   Borrow / Repay / SupplyCollateral / WithdrawCollateral / Liquidate logs of the supported markets, from their
 *           creation, with a persisted cursor and the known (market, borrower) set; adaptive log ranges. Every touched
 *           position is re-read. Every borrower emits Borrow before it owes anything, so the known set is complete
 *           once the cursor reaches the head; coverage (sum of position borrow shares / market total) shows it.
 *   scan    every scan (= every block): market(), the oracle's price() and the IRM's borrowRateView() of every market,
 *           plus the at-risk (HF < APEX_MORPHO_AT_RISK_HF) and touched positions, through Multicall3 (JSON-RPC batches
 *           if Multicall3 is absent). A RedStone ValueUpdate / Chainlink AnswerUpdated of one of a market's feeds
 *           re-reads every open position of that market; all open positions are re-read every APEX_MORPHO_RECONCILE_MS.
 *           While far behind, the index runs in the background so scans stay fast.
 *   health  borrow assets with interest accrued to the block timestamp (borrowRateView x elapsed, wTaylorCompounded),
 *           rounded up as Morpho does; liquidatable iff collateral x price / 1e36 x lltv < borrow assets. Exchange-rate
 *           (fundamental) oracle markets move only with accrual: their utilization and borrow rate are reported.
 *   plan    executeMorphoLiquidation (path E) over whitelisted pools (<= 3 hops through WHYPE / USDC / USD₮0), sized by
 *           simulate-and-bisect: a too-shallow route makes Morpho's transferFrom (or a pool) revert instead of
 *           reporting InsufficientProfit, so a failing size is treated as too large, never as unprofitable.
 */

import fs from "node:fs";
import path from "node:path";
import { ethers } from "ethers";
import { TOKENS, MORPHO_BLUE, ethCall, decodeResult } from "./hyperevm_common.mjs";

export const MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11";      // 3,808 bytes on HyperEVM (2026-11-26)
// The earliest supported market (WHYPE/USD₮0@0.625) was created at block 3,586,733.
export const MORPHO_START_BLOCK = 3_586_000;

// Research F, section 8.6: the markets with a usable exit (<= 75 bp at $100k against bonuses >= 438 bp), about $33M of
// borrows on 2026-11-26. Left out: AVLT/USD₮0 (insolvent), the USR markets (price() reverts), limUSD, lstHYPE, beHYPE,
// wstHYPE, USDe and the beatUSD wrappers (no executor-compatible exit). Each id is checked against its on-chain params.
// oracle: "market" (follows DEX/CEX prices), "fundamental" (exchange rate only: moves with interest accrual),
// "fundamental_x_market" (exchange rate times a market leg).
export const MORPHO_MARKETS = [
  { label: "WHYPE/USDC@0.77", id: "0xd7d38220652d19c87099c3b23de9a70a1893620a050c635d1a94bd947c9c59a8", oracle: "market" },
  { label: "kHYPE/USDC@0.77", id: "0x96c47d3797394dd25e33f814216793a89d2e6edcc54d1dac3ab4c2b2d82a73b9", oracle: "market" },
  { label: "kHYPE/USDC@0.625", id: "0xe7aa046832007a975d4619260d221229e99cc27da2e6ef162881202b4cd2349b", oracle: "fundamental_x_market" },
  { label: "WHYPE/USDT0@0.625", id: "0xace279b5c6eff0a1ce7287249369fa6f4d3d32225e1629b04ef308e0eb568fb0", oracle: "market" },
  { label: "kHYPE/USDT0@0.625", id: "0x78f6b57d825ef01a5dc496ad1f426a6375c685047d07a30cd07ac5107ffc7976", oracle: "fundamental_x_market" },
  { label: "kHYPE/WHYPE@0.86", id: "0x64e7db7f042812d4335947a7cdf6af1093d29478aff5f1ccd93cc67f8aadfddc", oracle: "fundamental" },
  { label: "WHYPE/USDC@0.625", id: "0xd13b1bad542045a8dc729fa0ffcc4f538b9771592c2666e1f09667dcf85804fc", oracle: "market" },
  { label: "kHYPE/USDT0@0.77", id: "0xd2e8f6fd195556222d7a0314d4fb93fdf84ae920faaebba6dbcf584ac865e1f5", oracle: "market" },
  { label: "WHYPE/USDC@0.86", id: "0xf1c3d487f417d00952e037e551fa01ec663092139d90e31fc901b3cd83f84ebb", oracle: "market" },
  { label: "WHYPE/USDT0@0.77", id: "0xd5a9fba2309a0b85972a96f2cc45f9784e786d712944d8fc0b31a6d9cb4f21d3", oracle: "market" },
  { label: "UBTC/USDC@0.77", id: "0x45af9c72aa97978e143a646498c8922058b7c6f18b6f7b05d7316c8cf7ab942f", oracle: "market" },
  { label: "UBTC/USDT0@0.77", id: "0x707dddc200e95dc984feb185abf1321cabec8486dca5a9a96fb5202184106e54", oracle: "market" },
];
export const ROUTE_HUBS = [TOKENS.WHYPE.address, TOKENS.USDC.address, TOKENS.USDT0.address];

// -------------------------------------------------------------------------------------------------------------
// Morpho Blue math (MathLib, SharesMathLib, liquidate()), exact BigInt
// -------------------------------------------------------------------------------------------------------------
export const WAD = 10n ** 18n;
export const ORACLE_PRICE_SCALE = 10n ** 36n;
const VIRTUAL_SHARES = 10n ** 6n;
const VIRTUAL_ASSETS = 1n;
const MAX_LIQUIDATION_INCENTIVE_FACTOR = 115n * 10n ** 16n;
const LIQUIDATION_CURSOR = 3n * 10n ** 17n;

export const mulDivDown = (x, y, d) => (x * y) / d;
export const mulDivUp = (x, y, d) => (x * y + (d - 1n)) / d;
export const wMulDown = (x, y) => (x * y) / WAD;
export const wDivDown = (x, y) => (x * WAD) / y;
export const wDivUp = (x, y) => mulDivUp(x, WAD, y);
export const toAssetsUp = (s, ta, ts) => mulDivUp(s, ta + VIRTUAL_ASSETS, ts + VIRTUAL_SHARES);
export const toAssetsDown = (s, ta, ts) => mulDivDown(s, ta + VIRTUAL_ASSETS, ts + VIRTUAL_SHARES);
export const toSharesUp = (a, ta, ts) => mulDivUp(a, ts + VIRTUAL_SHARES, ta + VIRTUAL_ASSETS);

/** e^(x n) - 1, the three-term Taylor expansion Morpho uses for continuous compounding. */
export function wTaylorCompounded(x, n) {
  const first = x * n;
  const second = mulDivDown(first, first, 2n * WAD);
  const third = mulDivDown(second, first, 3n * WAD);
  return first + second + third;
}

export function liquidationIncentiveFactor(lltv) {
  const v = wDivDown(WAD, WAD - wMulDown(LIQUIDATION_CURSOR, WAD - lltv));
  return v < MAX_LIQUIDATION_INCENTIVE_FACTOR ? v : MAX_LIQUIDATION_INCENTIVE_FACTOR;
}

export function marketId(p) {
  return ethers.keccak256(ethers.AbiCoder.defaultAbiCoder().encode(
    ["address", "address", "address", "address", "uint256"], [p.loanToken, p.collateralToken, p.oracle, p.irm, p.lltv],
  ));
}

/** Market totals with interest accrued to `timestamp` (Morpho _accrueInterest; the fee only mints supply shares). */
export function accrue(market, borrowRate, timestamp) {
  const elapsed = BigInt(timestamp) - BigInt(market.lastUpdate);
  if (elapsed <= 0n || !borrowRate) return { ...market };
  const interest = wMulDown(market.totalBorrowAssets, wTaylorCompounded(BigInt(borrowRate), elapsed));
  return { ...market, totalBorrowAssets: market.totalBorrowAssets + interest, totalSupplyAssets: market.totalSupplyAssets + interest, lastUpdate: BigInt(timestamp) };
}

/** Morpho _isHealthy, plus HF = maxBorrow / borrowAssets (WAD). */
export function positionHealth(pos, mkt, price, lltv) {
  const borrowAssets = toAssetsUp(pos.borrowShares, mkt.totalBorrowAssets, mkt.totalBorrowShares);
  const maxBorrow = wMulDown(mulDivDown(pos.collateral, price, ORACLE_PRICE_SCALE), lltv);
  return {
    borrowAssets, maxBorrow,
    liquidatable: borrowAssets > maxBorrow,
    hfWad: borrowAssets === 0n ? ethers.MaxUint256 : (maxBorrow * WAD) / borrowAssets,
  };
}

/** liquidate() with seizedAssets set: the repaid shares and assets. */
export function liquidationBySeized(seizedAssets, mkt, price, lif) {
  const quoted = mulDivUp(seizedAssets, price, ORACLE_PRICE_SCALE);
  const repaidShares = toSharesUp(wDivUp(quoted, lif), mkt.totalBorrowAssets, mkt.totalBorrowShares);
  return { seizedAssets, repaidShares, repaidAssets: toAssetsUp(repaidShares, mkt.totalBorrowAssets, mkt.totalBorrowShares) };
}

/** liquidate() with repaidShares set: the seized collateral and repaid assets. */
export function liquidationByShares(repaidShares, mkt, price, lif) {
  const seizedAssets = mulDivDown(wMulDown(toAssetsDown(repaidShares, mkt.totalBorrowAssets, mkt.totalBorrowShares), lif), ORACLE_PRICE_SCALE, price);
  return { seizedAssets, repaidShares, repaidAssets: toAssetsUp(repaidShares, mkt.totalBorrowAssets, mkt.totalBorrowShares) };
}

/** The largest liquidation of a position: close the whole debt (repaidShares = borrowShares, no dust), or, when the
 * collateral does not cover that (bad debt), seize all the collateral. */
export function maxLiquidation(pos, mkt, price, lif) {
  const full = liquidationByShares(pos.borrowShares, mkt, price, lif);
  if (full.seizedAssets <= pos.collateral) return { mode: "shares", ...full };
  return { mode: "seized", ...liquidationBySeized(pos.collateral, mkt, price, lif) };
}

/**
 * Routes from -> to over pools, up to maxHops, intermediate tokens from `hubs`, no pool used twice; cheapest total
 * fee first (the executor's simulation decides; fees are only an ordering).
 */
export function findRoutesMulti(pools, from, to, { hubs = ROUTE_HUBS, maxHops = 3, limit = 3 } = {}) {
  const f = from.toLowerCase();
  const t = to.toLowerCase();
  if (f === t) return [];
  const hubSet = new Set(hubs.map((h) => h.toLowerCase()));
  const out = [];
  const other = (p, a) => (p.token0 === a ? p.token1 : p.token1 === a ? p.token0 : null);
  const walk = (tok, legs, used, seen) => {
    if (legs.length >= maxHops) return;
    for (const p of pools) {
      if (used.has(p.address)) continue;
      const nxt = other(p, tok);
      if (!nxt) continue;
      const leg = { pool: p, from: tok, to: nxt };
      if (nxt === t) out.push([...legs, leg]);
      else if (hubSet.has(nxt) && !seen.has(nxt)) walk(nxt, [...legs, leg], new Set([...used, p.address]), new Set([...seen, nxt]));
    }
  };
  walk(f, [], new Set(), new Set([f]));
  const fee = (r) => r.reduce((s, l) => s + (l.pool.feePpm ?? 1_000_000), 0);
  return out.sort((a, b) => fee(a) - fee(b) || a.length - b.length).slice(0, limit);
}

/**
 * Simulate-and-bisect sizing. `simAt(size)` prices one size on the executor ({ ok, profit } or { ok:false, reason });
 * `sizeAt(fraction)` turns a fraction of the largest liquidation into a size. Every ladder rung is priced; then the
 * interval between the most profitable rung and the next larger one (failed or less profitable) is bisected.
 */
export async function sizeBySimulation({ simAt, sizeAt, fractions, bisectSteps, abortIf = () => false }) {
  const ladder = [...new Set(fractions)].sort((a, b) => b - a);
  const tried = [];
  const rungs = await Promise.all(ladder.map(async (f) => ({ f, size: sizeAt(f), sim: await simAt(sizeAt(f)) })));
  for (const r of rungs) tried.push({ f: r.f, ok: r.sim.ok, profit: r.sim.ok ? r.sim.profit.toString() : null, reason: r.sim.ok ? null : r.sim.reason });
  if (rungs.some((r) => !r.sim.ok && abortIf(r.sim.reason))) return { best: null, tried, aborted: true };
  const ok = rungs.filter((r) => r.sim.ok && r.sim.profit > 0n);
  if (!ok.length) return { best: null, tried };
  let best = ok.reduce((a, b) => (b.sim.profit > a.sim.profit ? b : a));
  const above = rungs.filter((r) => r.f > best.f).sort((a, b) => a.f - b.f)[0];
  if (above) {
    let lo = best.f;
    let hi = above.f;
    for (let i = 0; i < bisectSteps; i++) {
      const mid = (lo + hi) / 2;
      const size = sizeAt(mid);
      const sim = await simAt(size);
      tried.push({ f: +mid.toFixed(6), ok: sim.ok, profit: sim.ok ? sim.profit.toString() : null, reason: sim.ok ? null : sim.reason, bisect: true });
      if (sim.ok && sim.profit > best.sim.profit) {
        best = { f: mid, size, sim };
        lo = mid;
      } else {
        hi = mid;
      }
    }
  }
  return { best, tried };
}

// -------------------------------------------------------------------------------------------------------------
// I/O shell
// -------------------------------------------------------------------------------------------------------------
const MI = new ethers.Interface([
  "function market(bytes32) view returns (uint128 totalSupplyAssets,uint128 totalSupplyShares,uint128 totalBorrowAssets,uint128 totalBorrowShares,uint128 lastUpdate,uint128 fee)",
  "function position(bytes32,address) view returns (uint256 supplyShares,uint128 borrowShares,uint128 collateral)",
  "function idToMarketParams(bytes32) view returns (address loanToken,address collateralToken,address oracle,address irm,uint256 lltv)",
  "event Borrow(bytes32 indexed id, address caller, address indexed onBehalf, address indexed receiver, uint256 assets, uint256 shares)",
  "event Repay(bytes32 indexed id, address indexed caller, address indexed onBehalf, uint256 assets, uint256 shares)",
  "event SupplyCollateral(bytes32 indexed id, address indexed caller, address indexed onBehalf, uint256 assets)",
  "event WithdrawCollateral(bytes32 indexed id, address caller, address indexed onBehalf, address indexed receiver, uint256 assets)",
  "event Liquidate(bytes32 indexed id, address indexed caller, address indexed borrower, uint256 repaidAssets, uint256 repaidShares, uint256 seizedAssets, uint256 badDebtAssets, uint256 badDebtShares)",
]);
const IRM = new ethers.Interface([
  "function borrowRateView((address loanToken,address collateralToken,address oracle,address irm,uint256 lltv) marketParams,(uint128 totalSupplyAssets,uint128 totalSupplyShares,uint128 totalBorrowAssets,uint128 totalBorrowShares,uint128 lastUpdate,uint128 fee) market) view returns (uint256)",
]);
const ORACLE = new ethers.Interface([
  "function price() view returns (uint256)",
  "function BASE_FEED_1() view returns (address)", "function BASE_FEED_2() view returns (address)",
  "function QUOTE_FEED_1() view returns (address)", "function QUOTE_FEED_2() view returns (address)",
]);
const FEED = new ethers.Interface([
  "function getPriceFeedAdapter() view returns (address)", "function getDataFeedId() view returns (bytes32)", "function aggregator() view returns (address)",
  "event ValueUpdate(uint256 value, bytes32 dataFeedId, uint256 updatedAt)",
  "event AnswerUpdated(int256 indexed current, uint256 indexed roundId, uint256 updatedAt)",
]);
const ERC20 = new ethers.Interface(["function decimals() view returns (uint8)"]);
const MC = new ethers.Interface([
  "function aggregate3((address target,bool allowFailure,bytes callData)[] calls) payable returns ((bool success,bytes returnData)[] returnData)",
]);
const POSITION_TOPICS = ["Borrow", "Repay", "SupplyCollateral", "WithdrawCollateral", "Liquidate"].map((n) => MI.getEvent(n).topicHash);
const T_VALUE = FEED.getEvent("ValueUpdate").topicHash;
const T_ANSWER = FEED.getEvent("AnswerUpdated").topicHash;
const MIN_LOG_CHUNK = 500;
const MC_CHUNK = 200;
const BATCH_CHUNK = 40;

/** The (market id, user) a position event touches, or null. */
export function positionKeyOfLog(lg) {
  try {
    const ev = MI.parseLog(lg);
    if (!ev) return null;
    const user = ev.name === "Liquidate" ? ev.args.borrower : ev.args.onBehalf;
    return `${String(ev.args.id).toLowerCase()}|${String(user).toLowerCase()}`;
  } catch {
    return null;
  }
}

export function createMorphoScanner({
  rpc, indexRpc = null, morpho = MORPHO_BLUE, config, markets = MORPHO_MARKETS, cachePath, now = () => Date.now(), getPools = () => [],
}) {
  const logs = indexRpc || rpc;
  const lc = (a) => String(a).toLowerCase();
  const indexIds = [...new Set(markets.map((m) => lc(m.id)))];   // every configured market is indexed, ready or not
  const indexSet = new Set(indexIds);
  const S = {
    enabled: [],                // ready markets: { label, id, oracle, params, lif, dec: { loan, col }, market, price, borrowRate, ... }
    disabled: [],               // { label, id, reason }
    byId: new Map(),
    useMulticall: false,
    cursor: null,               // last block whose position logs are indexed
    chunk: config.morphoLogChunkBlocks,
    known: new Set(),           // "id|user" ever touched in a supported market
    positions: new Map(),       // "id|user" -> { id, user, borrowShares, collateral, readAt }
    atRisk: new Set(),
    lastReconcileAt: 0,
    watch: { addrs: [], byKey: new Map() },
    oracleCursor: 0,
    indexErrors: 0,
    oracleUpdates: 0,
    lastSummary: null,
    indexing: null,             // the running index pass (a promise), if any
    lastIndex: null,
    pendingDirty: new Set(),    // positions the index touched, re-read by the next scan
    fullReadDone: false,
  };

  // ---- batched reads: Multicall3 (one eth_call per 200 reads) or JSON-RPC batches ------------------------------
  async function readMany(reqs) {
    if (!reqs.length) return [];
    const out = [];
    if (S.useMulticall) {
      for (let i = 0; i < reqs.length; i += MC_CHUNK) {
        const part = reqs.slice(i, i + MC_CHUNK);
        const data = MC.encodeFunctionData("aggregate3", [part.map(([, [o]]) => [o.to, true, o.data])]);
        try {
          const res = await rpc.call("eth_call", [{ to: MULTICALL3, data, gas: ethers.toQuantity(25_000_000) }, "latest"]);
          const [rows] = MC.decodeFunctionResult("aggregate3", res);
          for (const r of rows) out.push(r.success ? { ok: true, result: r.returnData } : { ok: false, error: { message: "revert", data: r.returnData } });
        } catch {
          out.push(...(await rpc.batch(part)));             // the multicall itself failed: one batch for this chunk
        }
      }
      return out;
    }
    for (let i = 0; i < reqs.length; i += BATCH_CHUNK) out.push(...(await rpc.batch(reqs.slice(i, i + BATCH_CHUNK))));
    return out;
  }

  // ---- cache --------------------------------------------------------------------------------------------------
  const idsKey = () => [...indexIds].sort().join(",");
  function loadCache() {
    if (!cachePath) return;
    try {
      const c = JSON.parse(fs.readFileSync(cachePath, "utf-8"));
      // A different Morpho or market set was indexed with other filters: start over rather than trust it.
      if (c.schema !== "APEX_MORPHO_POSITIONS_V1" || lc(c.morpho) !== lc(morpho) || c.markets !== idsKey()) return;
      S.cursor = Number.isInteger(c.cursor) ? c.cursor : null;
      S.chunk = Math.max(MIN_LOG_CHUNK, Math.min(config.morphoLogChunkBlocks, Number(c.chunk) || config.morphoLogChunkBlocks));
      for (const k of c.known || []) if (typeof k === "string" && indexSet.has(k.split("|")[0])) S.known.add(k);
    } catch {
      // first run
    }
  }
  function saveCache() {
    if (!cachePath) return;
    try {
      fs.mkdirSync(path.dirname(cachePath), { recursive: true });
      const tmp = `${cachePath}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify({
        schema: "APEX_MORPHO_POSITIONS_V1", morpho, markets: idsKey(), cursor: S.cursor, chunk: S.chunk, known: [...S.known],
        updated_utc: new Date(now()).toISOString(),
      }) + "\n");
      fs.renameSync(tmp, cachePath);
    } catch {
      // the cache is an optimisation
    }
  }

  // ---- init ---------------------------------------------------------------------------------------------------
  async function init() {
    // idempotent: a retry after a failed init starts from a clean market table
    S.enabled = [];
    S.disabled = [];
    S.byId = new Map();
    S.watch = { addrs: [], byKey: new Map() };
    const mcCode = await rpc.call("eth_getCode", [MULTICALL3, "latest"]).catch(() => "0x");
    S.useMulticall = typeof mcCode === "string" && mcCode.length > 2;
    const pres = await readMany(markets.map((m) => ethCall(morpho, MI, "idToMarketParams", [m.id])));
    const cands = [];
    markets.forEach((m, i) => {
      const d = decodeResult(MI, "idToMarketParams", pres[i]);
      if (!d) return S.disabled.push({ label: m.label, id: m.id, reason: "MARKET_PARAMS_UNREADABLE" });
      const params = { loanToken: d[0], collateralToken: d[1], oracle: d[2], irm: d[3], lltv: BigInt(d[4]) };
      if (params.loanToken === ethers.ZeroAddress) return S.disabled.push({ label: m.label, id: m.id, reason: "MARKET_NOT_CREATED" });
      if (lc(marketId(params)) !== lc(m.id)) return S.disabled.push({ label: m.label, id: m.id, reason: "ID_DOES_NOT_MATCH_PARAMS" });
      if (params.irm === ethers.ZeroAddress) return S.disabled.push({ label: m.label, id: m.id, reason: "NO_IRM" });
      cands.push({ ...m, id: lc(m.id), params, lif: liquidationIncentiveFactor(params.lltv) });
    });
    // decimals and a working oracle price (a market whose price() reverts cannot be liquidated: F found two)
    const reqs = cands.flatMap((m) => [ethCall(m.params.loanToken, ERC20, "decimals"), ethCall(m.params.collateralToken, ERC20, "decimals"), ethCall(m.params.oracle, ORACLE, "price")]);
    const res = await readMany(reqs);
    cands.forEach((m, i) => {
      const dl = decodeResult(ERC20, "decimals", res[3 * i])?.[0];
      const dc = decodeResult(ERC20, "decimals", res[3 * i + 1])?.[0];
      const px = decodeResult(ORACLE, "price", res[3 * i + 2])?.[0];
      if (dl == null || dc == null) return S.disabled.push({ label: m.label, id: m.id, reason: "TOKEN_DECIMALS_UNREADABLE" });
      if (px == null || BigInt(px) === 0n) return S.disabled.push({ label: m.label, id: m.id, reason: "ORACLE_PRICE_REVERTS" });
      const ready = { ...m, dec: { loan: Number(dl), col: Number(dc) }, price: BigInt(px), market: null, borrowRate: null, ok: false };
      S.enabled.push(ready);
      S.byId.set(m.id, ready);
    });
    await discoverOracleFeeds();
    loadCache();
    return { markets: S.enabled.length, disabled: S.disabled, multicall: S.useMulticall, cursor: S.cursor, known: S.known.size, oracleWatch: S.watch.addrs.length };
  }

  /** The feeds behind each market's MorphoChainlinkOracleV2 and where their updates are emitted: a RedStone feed's
   * adapter (ValueUpdate with its data feed id), a Chainlink proxy's aggregator, or the feed itself (AnswerUpdated).
   * An oracle of another shape is simply not watched: its price is still read every scan. */
  async function discoverOracleFeeds() {
    const legs = ["BASE_FEED_1", "BASE_FEED_2", "QUOTE_FEED_1", "QUOTE_FEED_2"];
    const r1 = await readMany(S.enabled.flatMap((m) => legs.map((l) => ethCall(m.params.oracle, ORACLE, l))));
    const feeds = new Map();                                    // feed -> Set(market id)
    S.enabled.forEach((m, i) => legs.forEach((l, j) => {
      const a = decodeResult(ORACLE, l, r1[i * legs.length + j])?.[0];
      if (a && a !== ethers.ZeroAddress) {
        if (!feeds.has(lc(a))) feeds.set(lc(a), new Set());
        feeds.get(lc(a)).add(m.id);
      }
    }));
    const list = [...feeds.keys()];
    const r2 = await readMany(list.flatMap((f) => [ethCall(f, FEED, "getPriceFeedAdapter"), ethCall(f, FEED, "getDataFeedId"), ethCall(f, FEED, "aggregator")]));
    const addrs = new Set();
    const add = (key, ids) => {
      if (!S.watch.byKey.has(key)) S.watch.byKey.set(key, new Set());
      for (const id of ids) S.watch.byKey.get(key).add(id);
    };
    list.forEach((f, i) => {
      const ids = feeds.get(f);
      const adapter = decodeResult(FEED, "getPriceFeedAdapter", r2[3 * i])?.[0];
      const dataFeedId = decodeResult(FEED, "getDataFeedId", r2[3 * i + 1])?.[0];
      const agg = decodeResult(FEED, "aggregator", r2[3 * i + 2])?.[0];
      if (adapter && adapter !== ethers.ZeroAddress && dataFeedId) {
        addrs.add(lc(adapter));
        add(`${lc(adapter)}|${lc(dataFeedId)}`, ids);
      }
      if (agg && agg !== ethers.ZeroAddress) {
        addrs.add(lc(agg));
        add(lc(agg), ids);
      }
      addrs.add(f);
      add(f, ids);
    });
    S.watch.addrs = [...addrs];
  }

  // ---- indexing ---------------------------------------------------------------------------------------------
  async function indexLogs(head, dirty) {
    if (S.cursor == null) S.cursor = Math.max(0, config.morphoStartBlock - 1);
    let requests = 0;
    let found = 0;
    const start = S.cursor;
    while (S.cursor < head && requests < config.morphoIndexReqsPerScan) {
      const from = S.cursor + 1;
      const to = Math.min(head, from + S.chunk - 1);
      requests += 1;
      let res;
      try {
        res = await logs.call("eth_getLogs", [{ address: morpho, fromBlock: ethers.toQuantity(from), toBlock: ethers.toQuantity(to), topics: [POSITION_TOPICS, indexIds] }]);
      } catch {
        S.indexErrors += 1;
        if (S.chunk <= MIN_LOG_CHUNK) break;                  // smallest range failed too: retry next scan
        S.chunk = Math.max(MIN_LOG_CHUNK, Math.floor(S.chunk / 2));
        continue;
      }
      for (const lg of res || []) {
        const k = positionKeyOfLog(lg);
        if (k && indexSet.has(k.split("|")[0])) {
          S.known.add(k);
          dirty.add(k);
          found += 1;
        }
      }
      S.cursor = to;
      S.chunk = Math.min(config.morphoLogChunkBlocks, S.chunk * 2);
    }
    if (S.cursor !== start) saveCache();
    return { requests, logs: found, cursor: S.cursor, behind: Math.max(0, head - S.cursor), complete: S.cursor >= head, chunk: S.chunk };
  }

  /** Oracle updates (RedStone ValueUpdate, Chainlink AnswerUpdated) since the last scan -> market ids touched. */
  async function oracleLogs(head) {
    const touched = new Set();
    if (!S.watch.addrs.length || !head) return touched;
    const from = S.oracleCursor ? Math.max(S.oracleCursor + 1, head - 200) : head;
    if (from > head) return touched;
    try {
      const res = await logs.call("eth_getLogs", [{ address: S.watch.addrs, fromBlock: ethers.toQuantity(from), toBlock: ethers.toQuantity(head), topics: [[T_VALUE, T_ANSWER]] }]);
      for (const lg of res || []) {
        const a = lc(lg.address);
        let key = a;
        if (lg.topics?.[0] === T_VALUE) {
          try {
            key = `${a}|${lc(FEED.parseLog(lg).args.dataFeedId)}`;
          } catch {
            continue;
          }
        }
        for (const id of S.watch.byKey.get(key) || []) touched.add(id);
        S.oracleUpdates += 1;
      }
      S.oracleCursor = head;
    } catch {
      // the per-scan price() read still sees the update
    }
    return touched;
  }

  // ---- reads --------------------------------------------------------------------------------------------------
  async function readMarkets() {
    const res = await readMany(S.enabled.flatMap((m) => [ethCall(morpho, MI, "market", [m.id]), ethCall(m.params.oracle, ORACLE, "price")]));
    const rateReqs = [];
    S.enabled.forEach((m, i) => {
      const d = decodeResult(MI, "market", res[2 * i]);
      const px = decodeResult(ORACLE, "price", res[2 * i + 1])?.[0];
      m.prevPrice = m.price;
      m.ok = Boolean(d && px != null && BigInt(px) > 0n);
      if (!m.ok) return;
      m.price = BigInt(px);
      m.market = {
        totalSupplyAssets: BigInt(d[0]), totalSupplyShares: BigInt(d[1]), totalBorrowAssets: BigInt(d[2]),
        totalBorrowShares: BigInt(d[3]), lastUpdate: BigInt(d[4]), fee: BigInt(d[5]),
      };
      rateReqs.push([m, ethCall(m.params.irm, IRM, "borrowRateView", [m.params, Object.values(m.market)])]);
    });
    const rates = await readMany(rateReqs.map(([, r]) => r));
    rateReqs.forEach(([m], i) => {
      const r = decodeResult(IRM, "borrowRateView", rates[i])?.[0];
      m.borrowRate = r == null ? null : BigInt(r);
      // An unreadable rate would under-state the debt: such a market is not evaluated this scan (fail closed).
      if (m.borrowRate == null) m.ok = false;
    });
  }

  async function readPositions(keys) {
    const list = keys.filter((k) => S.byId.has(k.split("|")[0]));
    const res = await readMany(list.map((k) => {
      const [id, user] = k.split("|");
      return ethCall(morpho, MI, "position", [id, user]);
    }));
    list.forEach((k, i) => {
      const d = decodeResult(MI, "position", res[i]);
      if (!d) return;                                         // keep the last good read
      const [id, user] = k.split("|");
      const borrowShares = BigInt(d[1]);
      if (borrowShares === 0n) S.positions.delete(k);        // repaid or liquidated: back when it borrows again
      else S.positions.set(k, { id, user, borrowShares, collateral: BigInt(d[2]), readAt: now() });
    });
    return list.length;
  }

  // ---- one scan -------------------------------------------------------------------------------------------------
  /** Refresh index, markets and positions; compute every position's health at `timestamp` (the head's timestamp). */
  async function refresh({ head, timestamp, px }) {
    const t0 = now();
    const dirty = new Set();
    // Far behind (the first index), the log index runs in the background so scans stay fast; within one log range of
    // the head it runs inside the scan, so a position event is seen in the scan of its block.
    const behind = head - (S.cursor ?? Math.max(0, config.morphoStartBlock - 1));
    if (!S.indexing) {
      S.indexing = indexLogs(head, S.pendingDirty)
        .then((r) => (S.lastIndex = r))
        .catch((err) => (S.lastIndex = { error: String(err?.message || err).slice(0, 120), cursor: S.cursor }))
        .finally(() => { S.indexing = null; });
    }
    const index = behind <= S.chunk ? await S.indexing : { ...(S.lastIndex || {}), cursor: S.cursor, behind, complete: false, background: true };
    for (const k of S.pendingDirty) dirty.add(k);
    S.pendingDirty.clear();
    const oracleTouched = await oracleLogs(head);
    const triggers = [];
    // Only open positions can become liquidatable: a repaid one owes again only through a Borrow, which the index sees.
    for (const id of oracleTouched) {
      triggers.push({ kind: "ORACLE_UPDATE_EVENT", market: S.byId.get(id)?.label });
      for (const k of S.positions.keys()) if (k.startsWith(id)) dirty.add(k);
    }
    let reconciled = false;
    if (now() - S.lastReconcileAt >= config.morphoReconcileMs) {
      // the first read covers every known pair (cached from an earlier run); later ones the open positions
      for (const k of S.fullReadDone ? S.positions.keys() : S.known) dirty.add(k);
      S.fullReadDone = true;
      S.lastReconcileAt = now();
      reconciled = true;
    }
    await readMarkets();
    for (const m of S.enabled) {
      if (m.ok && m.prevPrice != null && m.prevPrice !== m.price) triggers.push({ kind: "ORACLE_PRICE_CHANGED", market: m.label, bp: +((Number(m.price) / Number(m.prevPrice) - 1) * 10_000).toFixed(2) });
    }
    const read = await readPositions([...new Set([...dirty, ...S.atRisk])]);

    const ts = BigInt(timestamp || Math.floor(now() / 1000));
    const pools = getPools();
    for (const m of S.enabled) {
      m.accrued = m.ok ? accrue(m.market, m.borrowRate, ts) : null;
      m.routes = findRoutesMulti(pools, m.params.collateralToken, m.params.loanToken, { limit: config.morphoMaxRoutes }).length;
      m.stats = { positions: 0, minHf: null, sumShares: 0n, debt: 0n };
    }
    const rows = [];
    const prevAtRisk = S.atRisk;
    S.atRisk = new Set();
    const atRiskWad = BigInt(Math.round(config.morphoAtRiskHf * 1e6)) * 10n ** 12n;
    for (const [k, pos] of S.positions) {
      const m = S.byId.get(pos.id);
      if (!m?.ok || !m.accrued) {
        if (prevAtRisk.has(k)) S.atRisk.add(k);                // re-read next scan, once its market reads again
        continue;
      }
      const h = positionHealth(pos, m.accrued, m.price, m.params.lltv);
      m.stats.positions += 1;
      m.stats.sumShares += pos.borrowShares;
      m.stats.debt += h.borrowAssets;
      const hf = Number(h.hfWad) / 1e18;
      if (m.stats.minHf == null || hf < m.stats.minHf) m.stats.minHf = hf;
      if (h.hfWad < atRiskWad) S.atRisk.add(k);
      const usd = px?.(m.params.loanToken);
      const debtUsd = usd ? (Number(h.borrowAssets) / 10 ** m.dec.loan) * usd.usd : null;
      rows.push({ key: k, market: m, pos, health: h, hf, debtUsd });
    }
    const priced = rows.filter((r) => r.debtUsd != null && r.debtUsd >= config.minLiqDebtUsd);
    const liquidatable = priced.filter((r) => r.health.liquidatable && r.market.routes > 0).sort((a, b) => b.debtUsd - a.debtUsd);
    const closest = priced.filter((r) => !r.health.liquidatable).sort((a, b) => a.hf - b.hf)[0] || null;
    const view = (r) => r && { market: r.market.label, borrower: r.pos.user, hf: +r.hf.toFixed(6), debtUsd: +r.debtUsd.toFixed(2) };
    S.lastSummary = {
      index, reconciled, positionsRead: read, triggers, latencyMs: now() - t0,
      positions: S.positions.size, known: S.known.size, atRisk: S.atRisk.size,
      liquidatableNow: liquidatable.length,
      liquidatableUnrouted: priced.filter((r) => r.health.liquidatable && r.market.routes === 0).length,
      closest: view(closest),
      liquidatable: liquidatable.slice(0, 20).map(view),       // the largest 20 (a cascade can list hundreds)
    };
    return { ...S.lastSummary, targets: liquidatable };
  }

  // ---- plan ---------------------------------------------------------------------------------------------------
  /**
   * executeMorphoLiquidation candidates for one liquidatable position: up to morphoMaxRoutes routes, each sized by
   * simulate-and-bisect on the executor. Returns calls carrying their simulation (the keeper's chooseBest uses it).
   */
  async function plan(target, { simulate, poolStep }) {
    const m = target.market;
    const pos = target.pos;
    const mp = { loanToken: m.params.loanToken, collateralToken: m.params.collateralToken, oracle: m.params.oracle, irm: m.params.irm, lltv: m.params.lltv };
    const routes = findRoutesMulti(getPools(), mp.collateralToken, mp.loanToken, { limit: config.morphoMaxRoutes });
    if (!routes.length) return { calls: [], reason: "NO_ROUTE", sizing: [] };
    const max = maxLiquidation(pos, m.accrued, m.price, m.lif);
    if (max.seizedAssets <= 0n) return { calls: [], reason: "NOTHING_TO_SEIZE", sizing: [] };
    const sizeAt = (f) => {
      if (f >= 1) return max.mode === "shares" ? { seized: 0n, shares: pos.borrowShares, f: 1 } : { seized: pos.collateral, shares: 0n, f: 1 };
      const seized = (max.seizedAssets * BigInt(Math.max(1, Math.round(f * 1e6)))) / 1_000_000n;
      return { seized: seized > 0n ? seized : 1n, shares: 0n, f };
    };
    const calls = [];
    const sizing = [];
    const healthy = (reason) => /healthy/i.test(String(reason || ""));
    for (const [ri, legs] of routes.entries()) {
      const steps = legs.map((l) => poolStep(l.pool, l.from, l.to));
      const argsFor = (sz, minProfit) => [ethers.getAddress(morpho), mp, pos.user, sz.seized, sz.shares, { minProfit, steps }];
      const simAt = (sz) => simulate("executeMorphoLiquidation", argsFor(sz, ethers.MaxUint256));
      const { best, tried, aborted } = await sizeBySimulation({
        simAt, sizeAt, fractions: config.morphoFractions, bisectSteps: config.morphoBisectSteps, abortIf: healthy,
      });
      const route = legs.map((l) => l.pool.label).join(">");
      sizing.push({ route, best: best ? +best.f.toFixed(6) : null, tried });
      if (aborted) return { calls: [], reason: "POSITION_HEALTHY_ON_CHAIN", sizing };
      if (!best) continue;
      const est = best.size.shares > 0n ? liquidationByShares(best.size.shares, m.accrued, m.price, m.lif) : liquidationBySeized(best.size.seized, m.accrued, m.price, m.lif);
      calls.push({
        label: `${(best.f * 100).toFixed(2)}%/r${ri}`, fn: "executeMorphoLiquidation", args: argsFor(best.size, 1n), profitToken: mp.loanToken,
        sim: best.sim, route, seizedAssets: est.seizedAssets, repaidAssets: est.repaidAssets, fraction: best.f,
      });
    }
    return { calls, reason: calls.length ? null : "NO_EXECUTABLE_SIZE", sizing };
  }

  // ---- status ---------------------------------------------------------------------------------------------------
  function status() {
    return {
      morpho, multicall: S.useMulticall, cursor: S.cursor, indexing: Boolean(S.indexing), known: S.known.size, positions: S.positions.size, atRisk: S.atRisk.size,
      indexErrors: S.indexErrors, oracleWatch: S.watch.addrs.length, oracleUpdates: S.oracleUpdates, disabled: S.disabled,
      markets: S.enabled.map((m) => {
        const tsa = m.market ? Number(m.market.totalSupplyAssets) : 0;
        const util = m.market && tsa > 0 ? Number(m.market.totalBorrowAssets) / tsa : null;
        const coverage = m.market && m.stats && m.market.totalBorrowShares > 0n ? Number((m.stats.sumShares * 1_000_000n) / m.market.totalBorrowShares) / 1e6 : null;
        return {
          label: m.label, id: m.id, oracle: m.oracle, ok: m.ok, routes: m.routes ?? null, lif: Number(m.lif) / 1e18,
          positions: m.stats?.positions ?? 0, minHf: m.stats?.minHf == null ? null : +m.stats.minHf.toFixed(6),
          utilization: util == null ? null : +util.toFixed(4),
          borrowApr: m.borrowRate == null ? null : +((Number(m.borrowRate) * 31_536_000) / 1e18).toFixed(4),
          // sum of known positions' borrow shares / the market's total: 1 once the index is complete
          coverage, sharesReconciled: Boolean(m.market && m.stats && m.stats.sumShares === m.market.totalBorrowShares),
          // exchange-rate oracles move only with interest accrual: utilization near 100 % pushes the rate up
          accrualWatch: m.oracle === "fundamental" ? { utilizationAlert: util != null && util >= 0.95 } : undefined,
        };
      }),
    };
  }

  return { init, refresh, plan, status, state: S, readMany };
}

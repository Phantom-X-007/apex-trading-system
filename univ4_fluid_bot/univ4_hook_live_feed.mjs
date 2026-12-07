/**
 * W69 (Lane B): live UniV4 (hooked or hookless) cycle feed for the univ4 engine, replacing the hand-written
 * UNIV4_OPPORTUNITIES_JSON rows when UNIV4_HOOK_LIVE_FEED_JSON is set. Read-only: it never signs or sends.
 *
 * Cycle:  HEADS  every provider, in parallel: eth_chainId + latest block
 *         PIN    the lowest head of the providers on the right chain; refuse if fewer than `quorum` are fresh and on
 *                the chain, or their heads are more than `maxHeadSpreadBlocks` apart
 *         READ   ONE Multicall3 aggregate3 eth_call at {blockHash, requireCanonical: true} on `quorum` providers in
 *                parallel; the raw return bytes must be identical (2 round trips per cycle in all)
 *         DECODE pure decoders below -> one opportunity row per configured cycle, stamped with (blockNumber, blockHash)
 * Invariants: every number of a row comes from the pinned block (pool slot0 / liquidity, PoolManager flash balance,
 *   Chainlink prices, base fee) or from the owner's config (pool keys, flash cap, stated hook fees, priority fee);
 *   exact BigInt only; a hop's depth is its virtual reserve in the current tick range and the cycle's input is capped
 *   so that no hop leaves that range (the model is exact inside it: capacity can be understated, never price).
 * Failure modes: a stale / future / wrong-chain / short-quorum head, diverging heads, a provider error or revert of
 *   the batch, disagreeing bytes, a malformed batch, a bad StateView manager or native price throw (the runner skips
 *   the whole sleeve); one bad pool, token or price fails only its own cycles (`onChainHydrationError`).
 */
import { decodeAddressAt, decodeAggregate3, decodeInt256At, decodeUint256At, encodeAggregate3, encodeCall, hexToBigInt,
  MULTICALL3_ADDRESS, mulDivDown, mulDivUp, normalizeAddress, normalizeBytes32, padAddress, padBytes32, parseDecimalToBigInt,
  Q192, toStrictBigInt, WAD, ZERO_ADDRESS } from "./rpc_safety.mjs";
import { decodeUniV4Slot0, LP_FEE_DYNAMIC_FLAG, STATE_VIEW_GET_LIQUIDITY_SELECTOR, STATE_VIEW_GET_SLOT0_SELECTOR } from "./univ4_scanner.mjs";
import { NO_L1_DATA_FEE_CHAIN_IDS, v4PoolKey } from "./univ4_fluid_live_plans.mjs";
import { tickToSqrtPriceX96, V4_MAX_TICK, V4_MIN_TICK } from "./flashloan_optimal_sizer.mjs";

export const LIVE_FEED_SOURCE = "univ4_hook_live_feed";
export const LIVE_FEED_SELECTORS = Object.freeze({
  latestRoundData: "0xfeaf968c", decimals: "0x313ce567", balanceOf: "0x70a08231", getEthBalance: "0x4d2301cc", poolManager: "0xdc4c90d3",
});
const S = LIVE_FEED_SELECTORS;
const Q96 = 1n << 96n;
const PPM = 1_000_000n;
const CHAIN_NAMES = Object.freeze({ 1: "ethereum", 999: "hyperevm", 43114: "avalanche", 11155111: "sepolia" });
const ROOT_KEYS = ["chainId", "stateView", "poolManager", "nativeUsdFeed", "quorum", "maxHeadAgeMs", "maxHeadSpreadBlocks", "maxFeedAgeS", "priorityFeeGwei", "tokens", "cycles"];
const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const bad = (msg) => { throw new RangeError(`UNIV4_HOOK_LIVE_FEED_JSON: ${msg}`); };
const fail = (code) => Object.assign(new Error(code), { code });
const keys = (o, allowed, what) => {
  if (!isObj(o)) bad(`${what} must be an object`);
  const extra = Object.keys(o).filter((k) => !allowed.includes(k));
  if (extra.length) bad(`${what}: unsupported key ${JSON.stringify(extra[0].slice(0, 40))}`);
  return o;
};
const int = (v, what, min, max) => { try { return toStrictBigInt(v, what, { min, max }); } catch { return bad(`${what} must be an integer in [${min}, ${max}]`); } };
const nz = (v, what) => { const a = normalizeAddress(v, what); return a === ZERO_ADDRESS ? bad(`${what} must be non-zero`) : a; };
const toWad = (raw, dec) => (dec <= 18n ? raw * 10n ** (18n - dec) : raw / 10n ** (dec - 18n));
const word = (data, i) => decodeUint256At(data, i);

/** Validate the owner's feed config (parsed JSON). Pure; throws RangeError. */
export function parseUniV4HookLiveFeedConfig(raw) {
  keys(raw, ROOT_KEYS, "config");
  const chainId = Number(int(raw.chainId, "chainId", 1n, 2n ** 32n - 1n));
  if (!NO_L1_DATA_FEE_CHAIN_IDS.has(chainId)) bad(`chainId ${chainId} has an L1 data fee this feed does not price`);
  const tokens = new Map();
  for (const [sym, t] of Object.entries(keys(raw.tokens, Object.keys(raw.tokens ?? {}), "tokens"))) {
    if (!/^[A-Za-z][A-Za-z0-9._-]{0,15}$/.test(sym) || tokens.size >= 16) bad(`token ${JSON.stringify(sym.slice(0, 20))} is not a symbol, or more than 16 tokens`);
    keys(t, ["address", "decimals", "usdFeed"], `tokens.${sym}`);
    const address = normalizeAddress(t.address, `tokens.${sym}.address`);
    if ([...tokens.values()].some((o) => o.address === address)) bad(`tokens.${sym}: address listed twice`);
    tokens.set(sym, { sym, address, decimals: int(t.decimals, `tokens.${sym}.decimals`, 0n, 36n), usdFeed: t.usdFeed === undefined ? null : nz(t.usdFeed, `tokens.${sym}.usdFeed`) });
  }
  const symOf = new Map([...tokens.values()].map((t) => [t.address, t]));
  if (!Array.isArray(raw.cycles) || raw.cycles.length < 1 || raw.cycles.length > 16) bad("cycles must hold 1..16 entries");
  const ids = new Set();
  const cycles = raw.cycles.map((c, ci) => {
    keys(c, ["id", "settlementToken", "maxFlashAmount", "hops"], `cycles[${ci}]`);
    if (typeof c.id !== "string" || !/^[A-Za-z0-9._-]{1,48}$/.test(c.id) || ids.has(c.id)) bad(`cycles[${ci}].id must be a unique short id`);
    ids.add(c.id);
    const settle = tokens.get(c.settlementToken) ?? bad(`cycles[${ci}].settlementToken is not in tokens`);
    if (settle.address !== ZERO_ADDRESS && !settle.usdFeed) bad(`cycles[${ci}]: settlement token ${settle.sym} needs a usdFeed`);
    let maxFlashWad;
    try { maxFlashWad = parseDecimalToBigInt(String(c.maxFlashAmount), 18); } catch { bad(`cycles[${ci}].maxFlashAmount must be a decimal string`); }
    if (maxFlashWad <= 0n) bad(`cycles[${ci}].maxFlashAmount must be positive`);
    if (!Array.isArray(c.hops) || c.hops.length < 2 || c.hops.length > 4) bad(`cycles[${ci}].hops must hold 2..4 hops`);
    let cur = settle;
    const hops = c.hops.map((h, hi) => {
      const what = `cycles[${ci}].hops[${hi}]`;
      keys(h, ["currency0", "currency1", "fee", "tickSpacing", "hooks", "zeroForOne", "beforeSwapFeePpm", "afterSwapFeePpm"], what);
      let key;
      try { key = v4PoolKey(h); } catch (err) { bad(`${what}: ${err.message}`); }
      if (typeof h.zeroForOne !== "boolean") bad(`${what}.zeroForOne must be true or false`);
      const [inAddr, outAddr] = h.zeroForOne ? [key.currency0, key.currency1] : [key.currency1, key.currency0];
      const tIn = symOf.get(inAddr); const tOut = symOf.get(outAddr);
      if (!tIn || !tOut || tIn !== cur) bad(`${what}: both currencies must be in tokens and the hop must start at ${cur.sym}`);
      cur = tOut;
      const dynamic = key.fee === LP_FEE_DYNAMIC_FLAG;
      if (dynamic && h.beforeSwapFeePpm === undefined) bad(`${what}: a dynamic-fee pool needs the reviewed hook's beforeSwapFeePpm`);
      if (!dynamic && h.beforeSwapFeePpm !== undefined) bad(`${what}: beforeSwapFeePpm is for dynamic-fee pools only`);
      const opt = (k) => (h[k] === undefined ? {} : { [k]: int(h[k], `${what}.${k}`, 0n, PPM - 1n) });
      return { key, zeroForOne: h.zeroForOne, tokenIn: tIn, tokenOut: tOut, ...opt("beforeSwapFeePpm"), ...opt("afterSwapFeePpm") };
    });
    if (cur !== settle) bad(`cycles[${ci}] must end at ${settle.sym}`);
    return { id: c.id, settle, maxFlashWad, hops };
  });
  return {
    chainId, stateView: nz(raw.stateView, "stateView"), poolManager: nz(raw.poolManager, "poolManager"),
    nativeUsdFeed: nz(raw.nativeUsdFeed, "nativeUsdFeed"), tokens, cycles,
    quorum: Number(int(raw.quorum ?? 2, "quorum", 2n, 4n)),
    maxHeadAgeMs: int(raw.maxHeadAgeMs ?? 15_000, "maxHeadAgeMs", 1_000n, 120_000n),
    maxHeadSpreadBlocks: int(raw.maxHeadSpreadBlocks ?? 2, "maxHeadSpreadBlocks", 0n, 8n),
    maxFeedAgeS: int(raw.maxFeedAgeS ?? 3_600, "maxFeedAgeS", 60n, 172_800n),
    priorityFeePerGasWei: (() => { try { return parseDecimalToBigInt(String(raw.priorityFeeGwei ?? "0"), 9); } catch { return bad("priorityFeeGwei must be a decimal string"); } })(),
  };
}

/** Chainlink AggregatorV3 latestRoundData + decimals -> USD micros per unit. Throws on a bad or stale round. */
export function decodeChainlinkUsdMicros(roundData, decimalsData, blockTimestampS, maxAgeS, { roundUp = false } = {}) {
  const roundId = word(roundData, 0); const answer = decodeInt256At(roundData, 1);
  const updatedAt = word(roundData, 3); const answeredInRound = word(roundData, 4); const dec = word(decimalsData, 0);
  if (answer <= 0n || dec > 18n || updatedAt === 0n || answeredInRound < roundId) throw fail("PRICE_FEED_INVALID");
  if (updatedAt > blockTimestampS || blockTimestampS - updatedAt > maxAgeS) throw fail("PRICE_FEED_STALE");
  return (roundUp ? mulDivUp : mulDivDown)(answer, 1_000_000n, 10n ** dec);
}

/** One V4 hop from StateView.getSlot0 + getLiquidity at the pinned block: price, depth and in-range input cap (WAD). */
export function decodeUniV4LiveHop(hop, slot0Data, liquidityData) {
  const { key, zeroForOne } = hop;
  const slot = decodeUniV4Slot0(slot0Data, { poolKeyFee: key.fee });
  const L = word(liquidityData, 0);
  if (!slot || L === 0n || L >= 1n << 128n) throw fail("V4_POOL_UNAVAILABLE");
  if (slot.lpFee >= PPM || (!slot.isDynamicFeeHook && slot.lpFee !== key.fee)) throw fail("V4_POOL_FEE_MISMATCH_OR_PAUSED");
  const pf = zeroForOne ? slot.protocolFee & 4095n : slot.protocolFee >> 12n;
  if (pf > 1000n) throw fail("V4_PROTOCOL_FEE_INVALID");
  const P = slot.sqrtPriceX96; const s = key.tickSpacing; const t = BigInt(slot.tick);
  const d0 = 10n ** (zeroForOne ? hop.tokenIn.decimals : hop.tokenOut.decimals);
  const d1 = 10n ** (zeroForOne ? hop.tokenOut.decimals : hop.tokenIn.decimals);
  // tokenOut per tokenIn in WAD, computed directly in each direction (never a rounded reciprocal), net of protocol fee
  const gross = zeroForOne ? (P * P * WAD * d0) / (Q192 * d1) : (Q192 * WAD * d1) / (P * P * d0);
  const spotPriceWad = mulDivDown(gross, PPM - pf, PPM);
  const lower = (t >= 0n ? t / s : -((-t + s - 1n) / s)) * s;
  const edge = zeroForOne ? (lower < V4_MIN_TICK ? V4_MIN_TICK : lower) : (lower + s > V4_MAX_TICK ? V4_MAX_TICK : lower + s);
  const B = tickToSqrtPriceX96(edge);
  const rawDepth = zeroForOne ? (L * Q96) / P : (L * P) / Q96;
  const rawCap = zeroForOne ? (B >= P ? 0n : (L * Q96 * (P - B)) / (P * B)) : (B <= P ? 0n : (L * (B - P)) / Q96);
  const dec = hop.tokenIn.decimals;
  if (spotPriceWad === 0n || rawDepth === 0n) throw fail("V4_POOL_UNAVAILABLE");
  return { slot, liquidity: L, spotPriceWad, poolLiquidityInWad: toWad(rawDepth, dec), segmentCapWad: toWad(rawCap, dec) };
}

function buildCalls(cfg) {
  const calls = []; const at = {};
  const push = (name, target, data) => { at[name] = calls.length; calls.push({ target, callData: data, allowFailure: true }); };
  push("manager", cfg.stateView, S.poolManager);
  push("native", cfg.nativeUsdFeed, S.latestRoundData); push("nativeDec", cfg.nativeUsdFeed, S.decimals);
  for (const t of cfg.tokens.values()) {
    if (t.address === ZERO_ADDRESS) push(`bal:${t.sym}`, MULTICALL3_ADDRESS, encodeCall(S.getEthBalance, padAddress(cfg.poolManager)));
    else { push(`dec:${t.sym}`, t.address, S.decimals); push(`bal:${t.sym}`, t.address, encodeCall(S.balanceOf, padAddress(cfg.poolManager))); }
    if (t.usdFeed) { push(`usd:${t.sym}`, t.usdFeed, S.latestRoundData); push(`usdDec:${t.sym}`, t.usdFeed, S.decimals); }
  }
  for (const c of cfg.cycles) for (const h of c.hops) {
    if (at[`s0:${h.key.id}`] !== undefined) continue;
    push(`s0:${h.key.id}`, cfg.stateView, encodeCall(STATE_VIEW_GET_SLOT0_SELECTOR, padBytes32(h.key.id)));
    push(`liq:${h.key.id}`, cfg.stateView, encodeCall(STATE_VIEW_GET_LIQUIDITY_SELECTOR, padBytes32(h.key.id)));
  }
  return { calls, at };
}

function parseHead(chainHex, blk, cfg, nowMs) {
  if (hexToBigInt(chainHex) !== BigInt(cfg.chainId)) throw fail("LIVE_FEED_WRONG_CHAIN");
  const number = hexToBigInt(blk?.number, { maxBits: 64 }); const ts = hexToBigInt(blk?.timestamp, { maxBits: 64 });
  const baseFee = hexToBigInt(blk?.baseFeePerGas, { maxBits: 128 });
  const age = BigInt(nowMs) - ts * 1000n;
  if (number === 0n || baseFee === 0n || age < -2_000n || age > cfg.maxHeadAgeMs) throw fail("LIVE_FEED_STALE_HEAD");
  return { number, hash: normalizeBytes32(blk?.hash, "block hash"), timestampS: ts, baseFeePerGasWei: baseFee };
}

/** Decode one pinned aggregate3 result into opportunity rows (pure). */
export function decodeUniV4HookLiveFeed(cfg, rows, at, head) {
  const data = (name) => { const r = rows[at[name]]; if (!r?.success || r.returnData === "0x") throw fail(`READ_FAILED:${name.split(":")[0]}`); return r.returnData; };
  if (decodeAddressAt(data("manager")) !== cfg.poolManager) throw fail("STATE_VIEW_MANAGER_MISMATCH");
  const nativeUsd = decodeChainlinkUsdMicros(data("native"), data("nativeDec"), head.timestampS, cfg.maxFeedAgeS, { roundUp: true });
  const tokenInfo = (t) => {
    if (t.address !== ZERO_ADDRESS && word(data(`dec:${t.sym}`), 0) !== t.decimals) throw fail("TOKEN_DECIMALS_MISMATCH");
    return { pmBalanceWad: toWad(word(data(`bal:${t.sym}`), 0), t.decimals),
      usd: t.usdFeed ? decodeChainlinkUsdMicros(data(`usd:${t.sym}`), data(`usdDec:${t.sym}`), head.timestampS, cfg.maxFeedAgeS) : nativeUsd };
  };
  const stamp = { blockNumber: head.number, blockHash: head.hash };
  return cfg.cycles.map((c) => {
    const base = { opportunityId: `univ4-live:${cfg.chainId}:${c.id}`, chain: CHAIN_NAMES[cfg.chainId], chainId: cfg.chainId,
      settlementToken: c.settle.sym, timestampMs: head.timestampS * 1000n, liveFeed: { source: LIVE_FEED_SOURCE, ...stamp, providers: cfg.quorum }, ...stamp };
    try {
      const settle = tokenInfo(c.settle);
      let cap = c.maxFlashWad < settle.pmBalanceWad ? c.maxFlashWad : settle.pmBalanceWad;
      let prefix = WAD;
      const hops = c.hops.map((h, i) => {
        tokenInfo(h.tokenIn);
        const live = decodeUniV4LiveHop(h, data(`s0:${h.key.id}`), data(`liq:${h.key.id}`));
        const hopCap = mulDivDown(live.segmentCapWad, WAD, prefix);
        if (hopCap < cap) cap = hopCap;
        prefix = mulDivUp(prefix, live.spotPriceWad, WAD);
        const lp = live.slot.lpFee;
        return { hopId: `${c.id}:${i}`, poolId: h.key.id, venue: "univ4", tokenIn: h.tokenIn.sym, tokenOut: h.tokenOut.sym,
          poolKey: { currency0: h.key.currency0, currency1: h.key.currency1, fee: h.key.fee, tickSpacing: h.key.tickSpacing, hooks: h.key.hooks },
          poolKeyFee: h.key.fee, baseLpFeePpm: lp, isDynamicFeeHook: live.slot.isDynamicFeeHook,
          ...(live.slot.isDynamicFeeHook ? { beforeSwapFeePpm: h.beforeSwapFeePpm > lp ? h.beforeSwapFeePpm : lp } : {}),
          ...(h.afterSwapFeePpm !== undefined ? { afterSwapFeePpm: h.afterSwapFeePpm } : {}),
          spotPriceWad: live.spotPriceWad, poolLiquidityInWad: live.poolLiquidityInWad, inRangeInputCapWad: live.segmentCapWad,
          sqrtPriceX96: live.slot.sqrtPriceX96, liquidity: live.liquidity, onChainTick: live.slot.tick, onChainProtocolFee: live.slot.protocolFee,
          zeroForOne: h.zeroForOne, hydratedOnChain: true, ...stamp };
      });
      return { ...base, settlementTokenPriceUsdMicros: settle.usd, nativePriceUsdMicros: nativeUsd, maxFlashAmountWad: cap,
        baseFeePerGasWei: head.baseFeePerGasWei, priorityFeePerGasWei: cfg.priorityFeePerGasWei, l1DataFeeUsdMicros: 0n, hops };
    } catch (err) {
      return { ...base, hops: [], onChainHydrationError: `LIVE_FEED_${err?.code ?? "DECODE_FAILED"}` };
    }
  });
}

/**
 * One live read cycle over `providers` (one read-only client per distinct RPC host, each with `call(method, params)`).
 * Returns { rows, blockNumber, blockHash, providersAgreed, timings }; throws (code) when the read cannot be trusted.
 */
export async function readUniV4HookLiveFeed({ providers, config, nowMs = Date.now(), clock = () => performance.now() }) {
  const cfg = config;
  const t0 = clock();
  if (!Array.isArray(providers) || providers.length < cfg.quorum) throw fail("LIVE_FEED_QUORUM_UNMET");
  const heads = await Promise.all(providers.map(async (p, i) => {
    try {
      const [chainHex, blk] = await Promise.all([p.call("eth_chainId", []), p.call("eth_getBlockByNumber", ["latest", false])]);
      return { i, ...parseHead(chainHex, blk, cfg, nowMs) };
    } catch (err) {
      return { i, error: err?.code ?? "LIVE_FEED_HEAD_UNREADABLE" };
    }
  }));
  const good = heads.filter((h) => !h.error).sort((a, b) => (a.number < b.number ? -1 : a.number > b.number ? 1 : a.i - b.i));
  if (good.length < cfg.quorum) {
    const seen = new Set(heads.map((h) => h.error));
    throw fail(["LIVE_FEED_WRONG_CHAIN", "LIVE_FEED_STALE_HEAD"].find((c) => seen.has(c)) ?? "LIVE_FEED_QUORUM_UNMET");
  }
  if (good.at(-1).number - good[0].number > cfg.maxHeadSpreadBlocks) throw fail("LIVE_FEED_HEAD_DIVERGENCE");
  const pin = good[0];
  const { calls, at } = buildCalls(cfg);
  const req = [{ to: MULTICALL3_ADDRESS, data: encodeAggregate3(calls) }, { blockHash: pin.hash, requireCanonical: true }];
  const t1 = clock();
  const raws = await Promise.all(good.slice(0, cfg.quorum).map((h) => providers[h.i].call("eth_call", req).catch(() => null)));
  const t2 = clock();
  if (raws.some((r) => typeof r !== "string")) throw fail("LIVE_FEED_READ_FAILED");
  if (raws.some((r) => r.toLowerCase() !== raws[0].toLowerCase())) throw fail("LIVE_FEED_PROVIDER_DISAGREEMENT");
  let rows;
  try { rows = decodeAggregate3(raws[0], { maxResults: calls.length + 1 }); } catch { throw fail("LIVE_FEED_MALFORMED_RETURN"); }
  if (rows.length !== calls.length) throw fail("LIVE_FEED_MALFORMED_RETURN");
  const out = decodeUniV4HookLiveFeed(cfg, rows, at, pin);
  const t3 = clock();
  return { rows: out, blockNumber: pin.number, blockHash: pin.hash, providersAgreed: cfg.quorum,
    timings: { headMs: t1 - t0, readMs: t2 - t1, decodeMs: t3 - t2, cycleMs: t3 - t0 } };
}

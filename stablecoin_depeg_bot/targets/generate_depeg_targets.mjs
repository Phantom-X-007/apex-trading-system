#!/usr/bin/env node
/**
 * APEX W69 (Lane B data) — generator for the stablecoin_depeg_bot pools file (STABLE_DEPEG_POOLS_FILE).
 *
 * Writes, next to this script (or --out DIR):
 *   depeg_pools.json                 the exact JSON array buildConfig() / scanStableDepegs() read (every spec "onChain")
 *   depeg_pools.provenance.json      every address: chain id, role, source, block number, verification date, checks;
 *                                    what was left out and why; the owner asks
 *   token_allowlist.proposed.json    a STABLE_DEPEG_TOKEN_ALLOWLIST_JSON value covering exactly the tokens the pools touch
 *                                    (a PROPOSAL: which tokens may be traded is the owner's call; the disarmed scan does
 *                                    not need it)
 *   owner_book.tokens.json           the verified token addresses + decimals in the owner-book format that
 *                                    scripts/generate_bot_routes.mjs --owner-book reads (chains.<id>.tokens.<SYMBOL>); the
 *                                    owner adds priceUsd, minProfit floors, routers and flash providers
 *
 * Sources (all public; every off-chain value is a hint until an on-chain read at the pinned block agrees):
 *   - token anchors: the table below, each address re-checked against the Uniswap default token list and the CoinGecko
 *     per-chain token list, then on chain (code, symbol(), decimals());
 *   - Curve pools: the Curve API pool list (discovery only), then on chain: coins(0), coins(1), no coins(2),
 *     get_balances(), A_precise(), fee(), stored_rates(), no gamma() (not a crypto pool), TVL from balances;
 *   - Uniswap V3 pools: UniswapV3Factory.getPool(token0, token1, fee) on chain (factory address cross-checked with
 *     Uniswap/sdk-core src/addresses.ts), then pool.factory(), token0(), token1(), fee(), liquidity(), slot0(), TVL;
 *   - Sky LitePSM (chain 1): the on-chain Sky chainlog (ChainLog.getAddress), cross-checked with chainlog.sky.money,
 *     then gem(), pocket(), tin(), tout(), dai() / usds() on chain.
 *
 * Read-only: eth_chainId / eth_blockNumber / eth_getBlockByNumber / eth_getCode / eth_call only (rpc_safety's
 * READ_ONLY_METHODS allowlist). Never reads a key, never signs or sends. Regenerate:
 *   node stablecoin_depeg_bot/targets/generate_depeg_targets.mjs [--rpc-1 URL] [--rpc-8453 URL] [--rpc-42161 URL]
 *        [--min-tvl-usd 50000] [--out DIR]
 */

import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import {
  CHAIN_NAMES, DEFAULT_RPC_URLS, FN, GENERATOR_SCHEMA, defineFn, fetchJson, genericFetch, isAddress, lc, mapLimit, openChainReader, parseFlags,
  stableJson, wholeUnits, writeOutputs,
} from "./target_gen_common.mjs";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
export const POOLS_FILE = "depeg_pools.json";
export const PROVENANCE_FILE = "depeg_pools.provenance.json";
export const ALLOWLIST_FILE = "token_allowlist.proposed.json";
export const OWNER_BOOK_FILE = "owner_book.tokens.json";
export const REGEN_COMMAND = "node stablecoin_depeg_bot/targets/generate_depeg_targets.mjs";
export const CHAIN_IDS = Object.freeze([1, 8453, 42161]);
const CHAIN_SLUG = Object.freeze({ 1: "eth", 8453: "base", 42161: "arb" });
export const DEFAULT_MIN_TVL_USD = 50_000n;
/** Uniswap V3 stable fee tiers considered (pips): 1 bp and 5 bp. A PSM DEX leg uses the 1 bp tier only ("clmm_1bp"). */
export const UNIV3_FEE_TIERS = Object.freeze([100n, 500n]);

/**
 * Token anchors: the stablecoins the depeg scanner names per chain (SUPPORTED_CHAINS[...].stablecoins in
 * psm_depeg_scanner.mjs), pinned BY ADDRESS. A Curve pool or Uniswap pool is only taken when both of its tokens are
 * anchors. `lists` names the public token lists the address must appear in (with `listSymbols`); `onChainSymbols` are
 * the accepted symbol() answers.
 */
export const TOKEN_ANCHORS = Object.freeze({
  1: Object.freeze([
    { symbol: "USDC", address: "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", decimals: 6, lists: ["uniswap", "coingecko"] },
    { symbol: "USDT", address: "0xdac17f958d2ee523a2206206994597c13d831ec7", decimals: 6, lists: ["uniswap", "coingecko"] },
    { symbol: "DAI", address: "0x6b175474e89094c44da98b954eedeac495271d0f", decimals: 18, lists: ["uniswap", "coingecko"] },
    { symbol: "USDS", address: "0xdc035d45d973e3ec169d2276ddab16f1e407384f", decimals: 18, lists: ["uniswap", "coingecko"] },
    { symbol: "crvUSD", address: "0xf939e0a03fb07f59a73314e73794be0e57ac1b4e", decimals: 18, lists: ["coingecko"] },
    { symbol: "USDe", address: "0x4c9edd5852cd905f086c759e8383e09bff1e68b3", decimals: 18, lists: ["coingecko"] },
    { symbol: "GHO", address: "0x40d16fc0246ad3160ccc09b8d0d3a2cd28ae6c2f", decimals: 18, lists: ["coingecko"] },
    { symbol: "BOLD", address: "0x6440f144b7e50d6a8439336510312d2f54beb01d", decimals: 18, lists: ["coingecko"] },
  ]),
  8453: Object.freeze([
    { symbol: "USDC", address: "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", decimals: 6, lists: ["uniswap", "coingecko"] },
    { symbol: "USDbC", address: "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca", decimals: 6, lists: ["uniswap", "coingecko"] },
    { symbol: "crvUSD", address: "0x417ac0e078398c154edfadd9ef675d30be60af93", decimals: 18, lists: ["coingecko"] },
  ]),
  42161: Object.freeze([
    { symbol: "USDC", address: "0xaf88d065e77c8cc2239327c5edb3a432268e5831", decimals: 6, lists: ["uniswap", "coingecko"] },
    { symbol: "USDT0", address: "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9", decimals: 6, lists: ["uniswap", "coingecko"], onChainSymbols: ["USD₮0", "USDT0"] },
    { symbol: "crvUSD", address: "0x498bf2b1e120fed3ad3d42ea2165e9b73f99c1e5", decimals: 18, lists: ["coingecko"] },
  ]),
});

/** UniswapV3Factory per chain, as published in Uniswap/sdk-core src/addresses.ts (re-checked there every run). */
export const UNIV3_FACTORY = Object.freeze({
  1: "0x1f98431c8ad98523631ae4a59f267346ea31f984",
  8453: "0x33128a8fc17869897dce68ed026d694621f6fdfd",
  42161: "0x1f98431c8ad98523631ae4a59f267346ea31f984",
});

/** Sky ChainLog (chain 1). Verified every run: getAddress("CHANGELOG") is itself, and chainlog.sky.money agrees. */
export const SKY_CHAINLOG = "0xda0ab1e0017debcd72be8599041a2aa3ba7e740f";
/** LitePSM entries taken from the chainlog: the DAI LitePSM and its USDS wrapper (both sell / buy USDC). */
export const SKY_PSM_KEYS = Object.freeze([
  { key: "MCD_LITE_PSM_USDC_A", stableGetter: "dai", protocolStable: "DAI" },
  { key: "WRAPPER_USDS_LITE_PSM_USDC_A", stableGetter: "usds", protocolStable: "USDS" },
]);

export const SOURCES = Object.freeze({
  uniswapTokenList: "https://tokens.uniswap.org",
  coingeckoTokenList: (chainId) => `https://tokens.coingecko.com/${{ 1: "ethereum", 8453: "base", 42161: "arbitrum-one" }[chainId]}/all.json`,
  curveApi: (chainId) => `https://api.curve.finance/v1/getPools/all/${CHAIN_NAMES[chainId]}`,
  uniswapSdkCore: "https://raw.githubusercontent.com/Uniswap/sdk-core/main/src/addresses.ts",
  skyChainlogApi: "https://chainlog.sky.money/api/mainnet/active.json",
});

const F = Object.freeze({
  coins: defineFn("coins(uint256)", ["uint256"], ["address"]),
  getBalances: defineFn("get_balances()", [], ["uint256[]"]),
  aPrecise: defineFn("A_precise()", [], ["uint256"]),
  curveFee: defineFn("fee()", [], ["uint256"]),
  offpeg: defineFn("offpeg_fee_multiplier()", [], ["uint256"]),
  storedRates: defineFn("stored_rates()", [], ["uint256[]"]),
  gamma: defineFn("gamma()", [], ["uint256"]),
  getPool: defineFn("getPool(address,address,uint24)", ["address", "address", "uint24"], ["address"]),
  v3Factory: defineFn("factory()", [], ["address"]),
  token0: defineFn("token0()", [], ["address"]),
  token1: defineFn("token1()", [], ["address"]),
  v3Fee: defineFn("fee()", [], ["uint24"]),
  liquidity: defineFn("liquidity()", [], ["uint128"]),
  slot0: defineFn("slot0()", [], ["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"]),
  chainlogGet: defineFn("getAddress(bytes32)", ["bytes32"], ["address"]),
  chainlogVersion: defineFn("version()", [], ["string"]),
  gem: defineFn("gem()", [], ["address"]),
  pocket: defineFn("pocket()", [], ["address"]),
  tin: defineFn("tin()", [], ["uint256"]),
  tout: defineFn("tout()", [], ["uint256"]),
  dai: defineFn("dai()", [], ["address"]),
  usds: defineFn("usds()", [], ["address"]),
});

export const bytes32Ascii = (s) => `0x${Buffer.from(String(s), "ascii").toString("hex").padEnd(64, "0")}`;
const short = (a) => lc(a).slice(2, 8);
const idPart = (s) => String(s).toLowerCase().replace(/[^a-z0-9]/g, "");

// ---------------------------------------------------------------------------------------------------------------
// Pure helpers (offline-testable)
// ---------------------------------------------------------------------------------------------------------------
export function anchorIndex(chainId) {
  return new Map((TOKEN_ANCHORS[chainId] ?? []).map((t) => [lc(t.address), t]));
}

/** Does a token list (Uniswap / CoinGecko format) carry this address on this chain with this symbol? */
export function tokenListHas(list, chainId, address, symbols) {
  const want = new Set(symbols.map((s) => s.toUpperCase()));
  return (Array.isArray(list?.tokens) ? list.tokens : []).some((t) => Number(t?.chainId) === Number(chainId) && lc(t?.address) === lc(address) && want.has(String(t?.symbol ?? "").toUpperCase()));
}

/**
 * Curve API rows (untrusted) -> candidate 2-coin pools whose coins are both anchors. `hintMinUsd` drops rows the API
 * itself reports as far below the TVL floor, so the generator does not read hundreds of empty pools; the TVL that
 * decides inclusion is always the on-chain one.
 */
export function curveCandidates(apiPools, chainId, { hintMinUsd = 0 } = {}) {
  const anchors = anchorIndex(chainId);
  const seen = new Set();
  const out = [];
  for (const p of Array.isArray(apiPools) ? apiPools : []) {
    const address = lc(p?.address);
    if (!isAddress(address) || seen.has(address)) continue;
    const coins = (Array.isArray(p?.coinsAddresses) ? p.coinsAddresses : []).map(lc).filter((a) => isAddress(a));
    if (coins.length !== 2 || coins[0] === coins[1] || !coins.every((a) => anchors.has(a))) continue;
    const hintUsd = Number(p?.usdTotal ?? 0);
    if (!(hintUsd >= hintMinUsd)) continue;
    seen.add(address);
    out.push({ chainId, address, coins, apiId: String(p?.id ?? ""), apiName: String(p?.name ?? "").slice(0, 80), apiUsdTotal: Math.round(hintUsd) });
  }
  return out.sort((a, b) => b.apiUsdTotal - a.apiUsdTotal || (a.address < b.address ? -1 : 1));
}

/** The bot's CURVE_CLMM_ARB spec: tokenA is the CLMM pool's token0, curve.idxA its Curve index (README "Pools file"). */
export function curveClmmSpec({ chainId, curve, clmm }) {
  const anchors = anchorIndex(chainId);
  const [t0, t1] = [clmm.token0, clmm.token1];
  const idxA = curve.coins.indexOf(t0);
  const idxB = curve.coins.indexOf(t1);
  if (idxA < 0 || idxB < 0) throw new Error(`curve pool ${curve.address} does not hold the CLMM pool's tokens`);
  const symA = anchors.get(t0).symbol;
  const symB = anchors.get(t1).symbol;
  const spec = {
    opportunityId: `${CHAIN_SLUG[chainId]}-${idPart(symA)}-${idPart(symB)}-curve-${short(curve.address)}-univ3-${clmm.fee}`,
    routeKind: "CURVE_CLMM_ARB",
    chainName: CHAIN_NAMES[chainId],
    chainId,
    pair: `${symA}/${symB}`,
    tokenA: symA,
    tokenB: symB,
    onChain: true,
    curve: { poolAddress: curve.address, idxA, idxB, decimals: curve.coins.map((c) => anchors.get(c).decimals) },
    clmm: { poolAddress: clmm.address, decimals0: anchors.get(t0).decimals, decimals1: anchors.get(t1).decimals },
  };
  if (curve.offpegFeeMultiplier === 0) spec.curve.offpegFeeMultiplier = 0;
  return spec;
}

/** The bot's PSM_DEX_ARB spec for a Sky LitePSM (or its USDS wrapper) against one DEX leg. */
export function psmDexSpec({ psm, dex }) {
  const chainId = 1;
  const anchors = anchorIndex(chainId);
  const gem = anchors.get(psm.gem);
  const stable = anchors.get(psm.stable);
  const base = {
    opportunityId: "",
    routeKind: "PSM_DEX_ARB",
    chainName: CHAIN_NAMES[chainId],
    chainId,
    pair: `${stable.symbol}/${gem.symbol}`,
    protocolStable: stable.symbol,
    reserveGem: gem.symbol,
    onChain: true,
    // mintCapRemainingUsdMicro "0" keeps the mint direction off (the LitePSM mint cap is not read on chain): owner ask.
    psm: { address: psm.address, protocol: "SKY_LITE_PSM", gemAddress: psm.gem, pocketAddress: psm.pocket, gemDecimals: gem.decimals, mintCapRemainingUsdMicro: "0" },
  };
  if (dex.kind === "clmm") {
    const stableIsToken0 = dex.token0 === psm.stable;
    base.opportunityId = `eth-${idPart(stable.symbol)}-${idPart(gem.symbol)}-${idPart(psm.key)}-univ3-${dex.fee}`.slice(0, 96);
    base.dex = { kind: "clmm_1bp", poolAddress: dex.address, stableIsToken0, decimals0: anchors.get(dex.token0).decimals, decimals1: anchors.get(dex.token1).decimals };
  } else {
    base.opportunityId = `eth-${idPart(stable.symbol)}-${idPart(gem.symbol)}-${idPart(psm.key)}-curve-${short(dex.address)}`.slice(0, 96);
    base.dex = {
      kind: "curve_stableswap_ng", poolAddress: dex.address, idxStable: dex.coins.indexOf(psm.stable), idxGem: dex.coins.indexOf(psm.gem),
      decimals: dex.coins.map((c) => anchors.get(c).decimals), ...(dex.offpegFeeMultiplier === 0 ? { offpegFeeMultiplier: 0 } : {}),
    };
  }
  return base;
}

/** Every token address a spec touches, per chain (the proposed STABLE_DEPEG_TOKEN_ALLOWLIST_JSON). */
export function specTokens(spec) {
  const anchors = anchorIndex(spec.chainId);
  const bySymbol = new Map([...anchors.values()].map((t) => [t.symbol, lc(t.address)]));
  const syms = spec.routeKind === "CURVE_CLMM_ARB" ? [spec.tokenA, spec.tokenB] : [spec.protocolStable, spec.reserveGem];
  return syms.map((s) => bySymbol.get(s));
}

/** The owner-book token section (scripts/generate_bot_routes.mjs format) for the tokens the specs touch. */
export function ownerBookTokens(specs) {
  const chains = {};
  for (const s of specs) {
    const anchors = anchorIndex(s.chainId);
    const tokens = (chains[s.chainId] ??= { tokens: {} }).tokens;
    for (const a of specTokens(s)) {
      const t = anchors.get(a);
      tokens[t.symbol] = { address: lc(t.address), decimals: t.decimals };
    }
  }
  const sorted = (o) => Object.fromEntries(Object.keys(o).sort().map((k) => [k, o[k]]));
  return { chains: Object.fromEntries(Object.keys(chains).sort((a, b) => Number(a) - Number(b)).map((c) => [c, { tokens: sorted(chains[c].tokens) }])) };
}

export function proposedAllowlist(specs) {
  const out = {};
  for (const s of specs) {
    const set = new Set(out[s.chainId] ?? []);
    specTokens(s).forEach((a) => set.add(a));
    out[s.chainId] = [...set].sort();
  }
  return Object.fromEntries(Object.keys(out).sort((a, b) => Number(a) - Number(b)).map((k) => [k, out[k]]));
}

// ---------------------------------------------------------------------------------------------------------------
// On-chain verification
// ---------------------------------------------------------------------------------------------------------------
function makeLedger() {
  const rows = new Map();
  return {
    add(reader, { address, role, source, checks, usedBy = null, extra = {} }) {
      const k = `${reader.chainId}|${lc(address)}|${role}`;
      const prev = rows.get(k);
      if (prev) {
        if (usedBy) prev.usedBy = [...new Set([...prev.usedBy, usedBy])].sort();
        return;
      }
      rows.set(k, { chainId: reader.chainId, address: lc(address), role, source, blockNumber: reader.blockNumber, verifiedOn: reader.verifiedOn, checks, usedBy: usedBy ? [usedBy] : [], ...extra });
    },
    rows: () => [...rows.values()].sort((a, b) => a.chainId - b.chainId || (a.role < b.role ? -1 : a.role > b.role ? 1 : a.address < b.address ? -1 : 1)),
  };
}

async function verifyAnchors(reader, lists, ledger) {
  const out = new Map();
  for (const t of TOKEN_ANCHORS[reader.chainId]) {
    const listSymbols = [t.symbol, ...(t.listSymbols ?? [])];
    const inLists = [];
    if (tokenListHas(lists.uniswap, reader.chainId, t.address, listSymbols)) inLists.push("uniswap");
    if (tokenListHas(lists.coingecko, reader.chainId, t.address, listSymbols)) inLists.push("coingecko");
    const missing = t.lists.filter((l) => !inLists.includes(l));
    if (missing.length) throw new Error(`anchor ${t.symbol} ${t.address} on chain ${reader.chainId} is not in the ${missing.join(", ")} token list(s)`);
    if (!(await reader.code(t.address))) throw new Error(`anchor ${t.symbol} ${t.address} has no code on chain ${reader.chainId}`);
    const sym = await reader.symbol(t.address);
    const dec = Number((await reader.call(t.address, FN.decimals))[0]);
    if (!(t.onChainSymbols ?? [t.symbol]).includes(sym)) throw new Error(`anchor ${t.address} symbol() is ${JSON.stringify(sym)}, expected ${t.symbol}`);
    if (dec !== t.decimals) throw new Error(`anchor ${t.symbol} decimals() is ${dec}, expected ${t.decimals}`);
    ledger.add(reader, {
      address: t.address, role: "token", source: `token anchor (${inLists.map((l) => (l === "uniswap" ? SOURCES.uniswapTokenList : SOURCES.coingeckoTokenList(reader.chainId))).join(" + ")})`,
      checks: ["code", `symbol()=${sym}`, `decimals()=${dec}`], extra: { symbol: t.symbol },
    });
    out.set(lc(t.address), t);
  }
  return out;
}

/** One Curve candidate -> { ok, pool | reason }. */
async function verifyCurvePool(reader, cand) {
  if (!(await reader.code(cand.address))) return { ok: false, reason: "no code" };
  const [c0, c1, c2] = await Promise.all([0n, 1n, 2n].map((i) => reader.tryCall(cand.address, F.coins, [i])));
  if (!c0.ok || !c1.ok || lc(c0.value[0]) !== cand.coins[0] || lc(c1.value[0]) !== cand.coins[1]) return { ok: false, reason: "coins(0)/coins(1) differ from the API" };
  if (c2.ok && isAddress(c2.value[0])) return { ok: false, reason: "more than 2 coins" };
  const gamma = await reader.tryCall(cand.address, F.gamma);
  if (gamma.ok) return { ok: false, reason: "crypto pool (gamma() readable): not a stableswap" };
  const [bal, amp, fee, off, rates] = await Promise.all([F.getBalances, F.aPrecise, F.curveFee, F.offpeg, F.storedRates].map((f) => reader.tryCall(cand.address, f)));
  if (!bal.ok) return { ok: false, reason: "no get_balances() (pre-NG pool): the bot's Curve reader (fetchCurvePoolOnChain) requires it" };
  if (!amp.ok || !fee.ok) return { ok: false, reason: "A_precise() / fee() unreadable" };
  const balances = bal.value[0];
  if (balances.length !== 2) return { ok: false, reason: `get_balances() returned ${balances.length} values` };
  const anchors = anchorIndex(reader.chainId);
  const tvl = balances.reduce((s, b, k) => s + wholeUnits(b, anchors.get(cand.coins[k]).decimals), 0n);
  const checks = [
    "code", `coins(0)=${cand.coins[0]}`, `coins(1)=${cand.coins[1]}`, "coins(2) none", "gamma() reverts (stableswap)",
    `get_balances()=[${balances.join(",")}]`, `A_precise()=${amp.value[0]}`, `fee()=${fee.value[0]}`,
    off.ok ? `offpeg_fee_multiplier()=${off.value[0]}` : "offpeg_fee_multiplier() absent (configured 0)",
    rates.ok ? "stored_rates() readable" : "stored_rates() absent (decimals configured)",
  ];
  return { ok: true, pool: { ...cand, offpegFeeMultiplier: off.ok ? null : 0, tvlUsd: tvl, checks } };
}

/** Best Uniswap V3 pool for an anchored pair among `tiers` with on-chain TVL >= minTvl, or null (+ reasons). */
async function bestUniV3Pool(reader, tokenX, tokenY, tiers, minTvl, cache) {
  const [t0, t1] = lc(tokenX) < lc(tokenY) ? [lc(tokenX), lc(tokenY)] : [lc(tokenY), lc(tokenX)];
  const key = `${t0}|${t1}|${tiers.join(",")}`;
  if (cache.has(key)) return cache.get(key);
  const factory = UNIV3_FACTORY[reader.chainId];
  const anchors = anchorIndex(reader.chainId);
  const tried = [];
  let best = null;
  for (const fee of tiers) {
    const got = await reader.tryCall(factory, F.getPool, [t0, t1, fee]);
    const pool = got.ok ? lc(got.value[0]) : null;
    if (!isAddress(pool)) {
      tried.push({ fee: Number(fee), reason: "no pool" });
      continue;
    }
    const [code, fac, a0, a1, f, liq, s0, b0, b1] = await Promise.all([
      reader.code(pool), reader.tryCall(pool, F.v3Factory), reader.tryCall(pool, F.token0), reader.tryCall(pool, F.token1), reader.tryCall(pool, F.v3Fee),
      reader.tryCall(pool, F.liquidity), reader.tryCall(pool, F.slot0), reader.tryCall(t0, FN.balanceOf, [pool]), reader.tryCall(t1, FN.balanceOf, [pool]),
    ]);
    const bad = !code ? "no code"
      : !fac.ok || lc(fac.value[0]) !== factory ? "factory() mismatch"
        : !a0.ok || !a1.ok || lc(a0.value[0]) !== t0 || lc(a1.value[0]) !== t1 ? "token0()/token1() mismatch"
          : !f.ok || f.value[0] !== fee ? "fee() mismatch"
            : !liq.ok || liq.value[0] <= 0n ? "zero in-range liquidity"
              : !s0.ok || s0.value[0] <= 0n ? "slot0() unreadable"
                : !b0.ok || !b1.ok ? "balanceOf(pool) unreadable" : null;
    if (bad) {
      tried.push({ fee: Number(fee), address: pool, reason: bad });
      continue;
    }
    const tvl = wholeUnits(b0.value[0], anchors.get(t0).decimals) + wholeUnits(b1.value[0], anchors.get(t1).decimals);
    if (tvl < minTvl) {
      tried.push({ fee: Number(fee), address: pool, reason: `TVL ${tvl} USD < ${minTvl}` });
      continue;
    }
    const cand = {
      address: pool, token0: t0, token1: t1, fee: Number(fee), tvlUsd: tvl,
      checks: ["code", `factory()=${factory}`, `getPool(token0,token1,${fee})=self`, `token0()=${t0}`, `token1()=${t1}`, `fee()=${fee}`, `liquidity()=${liq.value[0]}`, "slot0() readable", `balances ${b0.value[0]} / ${b1.value[0]}`],
    };
    if (!best || cand.tvlUsd > best.tvlUsd) best = cand;
  }
  const res = { best, tried };
  cache.set(key, res);
  return res;
}

async function verifySkyPsms(reader, chainlogApi, ledger) {
  const self = await reader.call(SKY_CHAINLOG, F.chainlogGet, [bytes32Ascii("CHANGELOG")]);
  if (lc(self[0]) !== SKY_CHAINLOG) throw new Error("Sky chainlog: getAddress(CHANGELOG) is not the chainlog itself");
  if (lc(chainlogApi?.CHANGELOG) !== SKY_CHAINLOG) throw new Error("chainlog.sky.money names a different CHANGELOG");
  const version = (await reader.call(SKY_CHAINLOG, F.chainlogVersion))[0];
  ledger.add(reader, { address: SKY_CHAINLOG, role: "sky-chainlog", source: `Sky ChainLog (${SOURCES.skyChainlogApi} CHANGELOG)`, checks: ["code", "getAddress(\"CHANGELOG\")=self", `version()=${version}`] });
  const anchors = anchorIndex(1);
  const bySym = new Map([...anchors.values()].map((t) => [t.symbol, lc(t.address)]));
  const out = [];
  for (const k of SKY_PSM_KEYS) {
    const addr = lc((await reader.call(SKY_CHAINLOG, F.chainlogGet, [bytes32Ascii(k.key)]))[0]);
    if (!isAddress(addr) || lc(chainlogApi?.[k.key]) !== addr) throw new Error(`Sky chainlog ${k.key}: on-chain ${addr} != chainlog.sky.money ${chainlogApi?.[k.key]}`);
    const gem = lc((await reader.call(addr, F.gem))[0]);
    const pocket = lc((await reader.call(addr, F.pocket))[0]);
    const stable = lc((await reader.call(addr, k.stableGetter === "dai" ? F.dai : F.usds))[0]);
    const tin = (await reader.call(addr, F.tin))[0];
    const tout = (await reader.call(addr, F.tout))[0];
    if (!(await reader.code(addr))) throw new Error(`${k.key} has no code`);
    if (gem !== bySym.get("USDC")) throw new Error(`${k.key}.gem() ${gem} is not the USDC anchor`);
    if (stable !== bySym.get(k.protocolStable)) throw new Error(`${k.key}.${k.stableGetter}() ${stable} is not the ${k.protocolStable} anchor`);
    if (lc(chainlogApi?.MCD_LITE_PSM_USDC_A_POCKET) !== pocket) throw new Error(`${k.key}.pocket() ${pocket} is not the chainlog MCD_LITE_PSM_USDC_A_POCKET`);
    ledger.add(reader, {
      address: addr, role: "sky-lite-psm", source: `Sky ChainLog getAddress("${k.key}") at ${SKY_CHAINLOG}`,
      checks: ["code", `gem()=${gem}`, `${k.stableGetter}()=${stable}`, `pocket()=${pocket}`, `tin()=${tin}`, `tout()=${tout}`], extra: { chainlogKey: k.key },
    });
    ledger.add(reader, { address: pocket, role: "sky-lite-psm-pocket", source: `${k.key}.pocket() = Sky ChainLog MCD_LITE_PSM_USDC_A_POCKET`, checks: ["pocket() equals the chainlog entry"] });
    out.push({ key: k.key, address: addr, gem, pocket, stable });
  }
  return out;
}

// ---------------------------------------------------------------------------------------------------------------
// Generation
// ---------------------------------------------------------------------------------------------------------------
export async function generateDepegTargets({ rpcUrls = DEFAULT_RPC_URLS, minTvlUsd = DEFAULT_MIN_TVL_USD, chainIds = CHAIN_IDS, fetchImpl = globalThis.fetch, log = () => {} } = {}) {
  const ledger = makeLedger();
  const excluded = [];
  const specs = [];
  const chains = {};
  const uniList = await fetchJson(SOURCES.uniswapTokenList, { fetchImpl });
  const sdkRes = await genericFetch(fetchImpl)(SOURCES.uniswapSdkCore, { method: "GET", signal: AbortSignal.timeout(60_000) });
  if (!sdkRes?.ok) throw new Error(`GET Uniswap/sdk-core addresses.ts failed: HTTP ${sdkRes?.status ?? "?"}`);
  const sdkCore = await sdkRes.text();
  for (const chainId of chainIds) {
    const reader = await openChainReader(chainId, rpcUrls[chainId] ?? DEFAULT_RPC_URLS[chainId], { fetchImpl });
    chains[chainId] = { chainName: CHAIN_NAMES[chainId], blockNumber: reader.blockNumber, verifiedOn: reader.verifiedOn };
    log(`chain ${chainId}: pinned block ${reader.blockNumber} (${reader.verifiedOn})`);
    const cgList = await fetchJson(SOURCES.coingeckoTokenList(chainId), { fetchImpl });
    await verifyAnchors(reader, { uniswap: uniList, coingecko: cgList }, ledger);
    const factory = UNIV3_FACTORY[chainId];
    if (!sdkCore.toLowerCase().includes(factory)) throw new Error(`UniswapV3Factory ${factory} is not in Uniswap/sdk-core addresses.ts`);
    if (!(await reader.code(factory))) throw new Error(`UniswapV3Factory ${factory} has no code on chain ${chainId}`);
    ledger.add(reader, { address: factory, role: "univ3-factory", source: `Uniswap/sdk-core src/addresses.ts (${SOURCES.uniswapSdkCore})`, checks: ["code", "listed in sdk-core v3CoreFactoryAddress"] });
    const v3Cache = new Map();

    // Curve stableswap pools x Uniswap V3 pools of the same pair
    const api = await fetchJson(SOURCES.curveApi(chainId), { fetchImpl });
    const cands = curveCandidates(api?.data?.poolData, chainId, { hintMinUsd: Number(minTvlUsd) / 10 });
    chains[chainId].curveApiCandidatesRead = cands.length;
    const checked = await mapLimit(cands, 3, (c) => verifyCurvePool(reader, c));
    const curvePools = [];
    cands.forEach((c, i) => {
      const r = checked[i];
      if (!r.ok) excluded.push({ chainId, address: c.address, what: `Curve pool ${c.apiName} (${c.apiId})`, reason: r.reason });
      else if (r.pool.tvlUsd < minTvlUsd) excluded.push({ chainId, address: c.address, what: `Curve pool ${c.apiName} (${c.apiId})`, reason: `on-chain TVL ${r.pool.tvlUsd} USD < ${minTvlUsd}` });
      else curvePools.push(r.pool);
    });
    for (const pool of curvePools) {
      const { best, tried } = await bestUniV3Pool(reader, pool.coins[0], pool.coins[1], UNIV3_FEE_TIERS, minTvlUsd, v3Cache);
      if (!best) {
        excluded.push({ chainId, address: pool.address, what: `Curve pool ${pool.apiName} (${pool.apiId})`, reason: `no Uniswap V3 pool of the same pair with TVL >= ${minTvlUsd} USD (${tried.map((t) => `${t.fee}: ${t.reason}`).join("; ")})` });
        continue;
      }
      const spec = curveClmmSpec({ chainId, curve: pool, clmm: best });
      specs.push(spec);
      ledger.add(reader, { address: pool.address, role: "curve-stableswap-pool", source: `Curve API ${SOURCES.curveApi(chainId)} (${pool.apiId}); verified on chain`, checks: pool.checks, usedBy: spec.opportunityId, extra: { tvlUsd: pool.tvlUsd.toString() } });
      ledger.add(reader, { address: best.address, role: "univ3-pool", source: `UniswapV3Factory(${factory}).getPool`, checks: best.checks, usedBy: spec.opportunityId, extra: { tvlUsd: best.tvlUsd.toString() } });
    }

    // Sky LitePSM (chain 1) x a 1 bp Uniswap V3 leg / a Curve stableswap leg of (protocol stable, USDC)
    if (chainId === 1) {
      const chainlogApi = await fetchJson(SOURCES.skyChainlogApi, { fetchImpl });
      for (const psm of await verifySkyPsms(reader, chainlogApi, ledger)) {
        const legs = [];
        const { best, tried } = await bestUniV3Pool(reader, psm.stable, psm.gem, [100n], minTvlUsd, v3Cache);
        if (best) legs.push({ kind: "clmm", ...best });
        else excluded.push({ chainId, address: psm.address, what: `${psm.key} x Uniswap V3 1 bp leg`, reason: tried.map((t) => `${t.fee}: ${t.reason}`).join("; ") });
        for (const pool of curvePools) {
          const pair = new Set(pool.coins);
          if (pair.has(psm.stable) && pair.has(psm.gem)) legs.push({ kind: "curve", ...pool });
        }
        for (const dex of legs) {
          const spec = psmDexSpec({ psm, dex });
          specs.push(spec);
          ledger.add(reader, { address: psm.address, role: "sky-lite-psm", source: "", checks: [], usedBy: spec.opportunityId });
          if (dex.kind === "clmm") ledger.add(reader, { address: dex.address, role: "univ3-pool", source: `UniswapV3Factory(${factory}).getPool`, checks: dex.checks, usedBy: spec.opportunityId, extra: { tvlUsd: dex.tvlUsd.toString() } });
          else ledger.add(reader, { address: dex.address, role: "curve-stableswap-pool", source: `Curve API ${SOURCES.curveApi(chainId)} (${dex.apiId}); verified on chain`, checks: dex.checks, usedBy: spec.opportunityId, extra: { tvlUsd: dex.tvlUsd.toString() } });
        }
      }
    }
  }
  specs.sort((a, b) => a.chainId - b.chainId || (a.opportunityId < b.opportunityId ? -1 : 1));
  const ids = new Set(specs.map((s) => s.opportunityId));
  if (ids.size !== specs.length) throw new Error("duplicate opportunityId in generated specs");
  return { specs, ledger: ledger.rows(), excluded, chains, minTvlUsd };
}

export const OWNER_ASKS = Object.freeze([
  "Trade vs watch: every spec in depeg_pools.json is scan-only. The bot only executes an opportunity that has an owner route in STABLE_DEPEG_EXECUTION_ROUTES_JSON (and STABLE_DEPEG_LIVE_ARMED=1); none is generated here. Pick which opportunityIds get a route.",
  "Size caps: no spec sets minFlashUsdMicro / maxFlashUsdMicro, so the scanner's existing defaults apply (CURVE_CLMM_ARB 10,000-2,000,000 USD, PSM_DEX_ARB 5,000-2,000,000 USD, always capped by pool depth). Set per-spec caps if you want smaller.",
  "Tokens allowed: token_allowlist.proposed.json lists exactly the tokens these pools touch. STABLE_DEPEG_TOKEN_ALLOWLIST_JSON stays blank in env.example (it is only needed to arm); copy the entries you accept.",
  "PSM mint direction: every Sky LitePSM spec carries mintCapRemainingUsdMicro \"0\", which keeps the mint (sellGem) direction off because the LitePSM mint cap is not read on chain. Raise it only after checking the ilk's remaining debt ceiling.",
  "TVL floor: pools below the --min-tvl-usd floor (default 50,000 USD of on-chain balances, both legs) are left out; lower it to watch thinner pools.",
]);

export function renderOutputs(result) {
  const { specs, ledger, excluded, chains, minTvlUsd } = result;
  const provenance = {
    schema: GENERATOR_SCHEMA,
    bot: "stablecoin_depeg_bot",
    envVar: "STABLE_DEPEG_POOLS_FILE",
    file: POOLS_FILE,
    regenerate: REGEN_COMMAND,
    params: { minTvlUsd: minTvlUsd.toString(), univ3FeeTiers: UNIV3_FEE_TIERS.map(Number), psmDexFeeTier: 100, chains: Object.keys(chains).map(Number) },
    counts: { specs: specs.length, byChain: Object.fromEntries(Object.keys(chains).map((c) => [c, specs.filter((s) => s.chainId === Number(c)).length])), addresses: ledger.length, excluded: excluded.length },
    chains,
    addresses: ledger,
    excluded: excluded.sort((a, b) => a.chainId - b.chainId || (a.address < b.address ? -1 : 1)),
    notIncluded: [
      "Uniswap V4 pools: the scanner's CLMM reader (fetchClmmPoolOnChain) calls slot0() / liquidity() on a pool contract; a V4 pool lives inside the PoolManager singleton and has no such contract, so no spec can point at one.",
      "Base (8453) and Arbitrum (42161) PSMs: Spark PSM3 is a swapExactIn pool with no tin() / tout() / pocket(), not a LitePSM, so it does not fit the PSM_DEX_ARB reader.",
      "Curve pools without get_balances() (pre-NG factory plain pools such as the crvUSD/USDC and crvUSD/USDT pools on Ethereum) cannot be read by the bot's Curve reader; they are listed under `excluded` when the API reports them above the TVL hint.",
    ],
    ownerAsks: OWNER_ASKS,
  };
  return [
    { name: POOLS_FILE, text: stableJson(specs) },
    { name: PROVENANCE_FILE, text: stableJson(provenance) },
    { name: ALLOWLIST_FILE, text: stableJson(proposedAllowlist(specs)) },
    { name: OWNER_BOOK_FILE, text: stableJson(ownerBookTokens(specs)) },
  ];
}

const USAGE = `usage: ${REGEN_COMMAND} [--rpc-1 URL] [--rpc-8453 URL] [--rpc-42161 URL] [--min-tvl-usd N] [--out DIR]
  read-only (eth_call / eth_getCode at one pinned block per chain); defaults to public key-free RPCs`;

export async function runCli(argv, { log = (s) => process.stdout.write(`${s}\n`), fetchImpl = globalThis.fetch } = {}) {
  const flags = parseFlags(argv, new Set(["rpc-1", "rpc-8453", "rpc-42161", "min-tvl-usd", "out"]));
  if (flags.help) {
    log(USAGE);
    return 0;
  }
  const rpcUrls = { ...DEFAULT_RPC_URLS };
  for (const c of CHAIN_IDS) if (flags[`rpc-${c}`]) rpcUrls[c] = flags[`rpc-${c}`];
  const minTvlUsd = flags["min-tvl-usd"] !== undefined ? BigInt(flags["min-tvl-usd"]) : DEFAULT_MIN_TVL_USD;
  const result = await generateDepegTargets({ rpcUrls, minTvlUsd, fetchImpl, log });
  const written = writeOutputs(flags.out ? path.resolve(flags.out) : SCRIPT_DIR, renderOutputs(result));
  log(`${result.specs.length} spec(s) (${CHAIN_IDS.map((c) => `${c}: ${result.specs.filter((s) => s.chainId === c).length}`).join(", ")}), ${result.excluded.length} excluded; wrote ${written.length} file(s)`);
  return 0;
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href;
if (isMain) {
  runCli(process.argv.slice(2)).then((code) => {
    process.exitCode = code;
  }, (err) => {
    process.stderr.write(`generate_depeg_targets: ${err?.message ?? err}\n`);
    process.exitCode = 1;
  });
}

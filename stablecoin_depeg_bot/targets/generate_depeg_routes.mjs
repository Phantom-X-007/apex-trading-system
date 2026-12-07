#!/usr/bin/env node
/**
 * APEX W69 (Lane B data) — generator for the stablecoin_depeg_bot owner execution routes and active token allowlist.
 *
 * Writes, next to this script (or --out DIR):
 *   depeg_routes.json              STABLE_DEPEG_EXECUTION_ROUTES_FILE: one V3 route per (opportunity, scan direction), keyed
 *                                  "<opportunityId>:<DIRECTION>" with a matching `direction` (resolveDepegRoute binds a
 *                                  plan only to the route for its own direction)
 *   token_allowlist.json           STABLE_DEPEG_TOKEN_ALLOWLIST_FILE: exactly the tokens the routes touch (each must be on
 *                                  #776's token_allowlist.proposed.json)
 *   depeg_routes.provenance.json   every venue / lender address (chain id, role, source, block, date, checks), the pool
 *                                  facts and lender balances the routes were built from, and each route's legs
 *
 * Inputs: the committed depeg_pools.json (+ its provenance for the UniswapV3Factory) and owner_book.tokens.json. New
 * addresses (Uniswap SwapRouter02, Morpho Blue, Balancer V2 Vault, Uniswap V4 PoolManager) are discovery hints from
 * the public sources below until an on-chain read at the pinned block agrees.
 *
 * Route shapes (the step templates of scripts/generate_bot_routes.mjs draftDepeg, which tests/node cross-checks):
 *   CURVE_CLMM_ARB  borrow tokenA (FROM_PLAN x flashUsdMicroToRaw), profit in tokenA
 *     CURVE_TO_CLMM  curveExchange(i=idxA, j=idxB) A->B, then SwapRouter02 exactInputSingle B->A (token0 = A: oneForZero)
 *     CLMM_TO_CURVE  SwapRouter02 exactInputSingle A->B (zeroForOne), then curveExchange(i=idxB, j=idxA) B->A
 *   PSM_DEX_ARB (Sky LitePSM DAI x UniV3 1 bp), REDEEM_VIA_PSM only: borrow a FIXED amount of DAI, psmBuyGem (LitePSM
 *     buyGem: fixed gemAmt, DAI pulled = gemAmt x to18ConversionFactor x (1 + tout)), then exactInputSingle USDC->DAI;
 *     profit in DAI. buyGem has no live-amount patch, so the route is fixed-size (the flash sizer skips it: NOT_SIZED).
 *     MINT_VIA_PSM (sellGem) gets no route: the pools file keeps mintCapRemainingUsdMicro "0" (owner decision).
 *
 * Read-only: eth_chainId / eth_blockNumber / eth_getBlockByNumber / eth_getCode / eth_call only (rpc_safety's
 * READ_ONLY_METHODS allowlist), one pinned block per chain. Never reads a key, never signs or sends. Regenerate:
 *   node stablecoin_depeg_bot/targets/generate_depeg_routes.mjs [--rpc-1 URL] [--rpc-42161 URL] [--out DIR]
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { abiEncode, keccak256 } from "../rpc_safety.mjs";
import { WRAPPED_NATIVE_BY_CHAIN } from "../../keepers_evm/executor_v3_encoder.mjs";
import { buildDepegLivePlans, depegRouteTokenAddresses, loadDepegRoutes, loadDepegTokenAllowlist } from "../depeg_live_plans.mjs";
import {
  CHAIN_NAMES, DEFAULT_RPC_URLS, FN, GENERATOR_SCHEMA, defineFn, fetchJson, genericFetch, isAddress, lc, openChainReader, parseFlags, stableJson,
  writeOutputs,
} from "./target_gen_common.mjs";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
export const ROUTES_FILE = "depeg_routes.json";
export const ALLOWLIST_FILE = "token_allowlist.json";
export const PROVENANCE_FILE = "depeg_routes.provenance.json";
export const REGEN_COMMAND = "node stablecoin_depeg_bot/targets/generate_depeg_routes.mjs";
export const CHAIN_IDS = Object.freeze([1, 42161]);
/** On-chain profit floor (route.minProfit) per route: 1 token unit of the (USD-pegged) profit token. */
export const MIN_PROFIT_TOKENS = 1n;
/** Fixed DAI flash size of the LitePSM redeem route (the scanner's 10,000 USD minimum search size). */
export const PSM_REDEEM_FIXED_DAI = 10_000n;
export const LENDER_ORDER = Object.freeze(["MORPHO", "BALANCER", "UNIV4"]);

/** Discovery hints (each re-checked on chain at the pinned block). */
export const VENUE_HINTS = Object.freeze({
  1: Object.freeze({
    swapRouter02: "0x68b3465833fb72a70ecdf485e0e4c7bd8665fc45",
    MORPHO: "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb",
    BALANCER: "0xba12222222228d8ba445958a75a0704d566bf2c8",
    UNIV4: "0x000000000004444c5dc75cb358380d2e3de08a90",
  }),
  42161: Object.freeze({
    swapRouter02: "0x68b3465833fb72a70ecdf485e0e4c7bd8665fc45",
    MORPHO: "0x6c247b1f6182318877311737bac0844baa518f5e",
    BALANCER: "0xba12222222228d8ba445958a75a0704d566bf2c8",
    UNIV4: "0x360e68faccca8ca495c1b759fd9eee466db9fb32",
  }),
});
export const SOURCES = Object.freeze({
  uniswapSdkCore: "https://raw.githubusercontent.com/Uniswap/sdk-core/main/src/addresses.ts",
  uniswapV4Deployments: "https://raw.githubusercontent.com/Uniswap/docs/main/content/protocols/v4/deployments.mdx",
  morphoAddresses: "https://raw.githubusercontent.com/morpho-org/sdks/main/packages/morpho-ts/src/addresses.ts",
  balancerVault: (net) => `https://raw.githubusercontent.com/balancer/balancer-deployments/master/v2/tasks/20210418-vault/output/${net}.json`,
});
const BALANCER_NETWORK = Object.freeze({ 1: "mainnet", 42161: "arbitrum" });

const F = Object.freeze({
  factory: defineFn("factory()", [], ["address"]),
  weth9: defineFn("WETH9()", [], ["address"]),
  weth: defineFn("WETH()", [], ["address"]),
  domainSeparator: defineFn("DOMAIN_SEPARATOR()", [], ["bytes32"]),
  feesCollector: defineFn("getProtocolFeesCollector()", [], ["address"]),
  owner: defineFn("owner()", [], ["address"]),
  coins: defineFn("coins(uint256)", ["uint256"], ["address"]),
  getDy: defineFn("get_dy(int128,int128,uint256)", ["int128", "int128", "uint256"], ["uint256"]),
  token0: defineFn("token0()", [], ["address"]),
  token1: defineFn("token1()", [], ["address"]),
  fee: defineFn("fee()", [], ["uint24"]),
  getPool: defineFn("getPool(address,address,uint24)", ["address", "address", "uint24"], ["address"]),
  gem: defineFn("gem()", [], ["address"]),
  dai: defineFn("dai()", [], ["address"]),
  pocket: defineFn("pocket()", [], ["address"]),
  tin: defineFn("tin()", [], ["uint256"]),
  tout: defineFn("tout()", [], ["uint256"]),
  conv: defineFn("to18ConversionFactor()", [], ["uint256"]),
});
const CURVE_EXCHANGE_SELECTOR = "3df02124"; // exchange(int128,int128,uint256,uint256), what the curveExchange step encodes
const LITE_PSM_HALTED = (1n << 256n) - 1n;
const pow10 = (d) => 10n ** BigInt(d);

// ---------------------------------------------------------------------------------------------------------------
// Pure route construction (offline; tests rebuild the committed routes from the recorded provenance facts)
// ---------------------------------------------------------------------------------------------------------------
function bookToken(book, chainId, symbol) {
  const t = book?.chains?.[String(chainId)]?.tokens?.[symbol];
  if (!t || !isAddress(t.address) || !Number.isSafeInteger(t.decimals)) throw new Error(`owner book has no verified ${symbol} on chain ${chainId}`);
  return { symbol, address: lc(t.address), decimals: t.decimals };
}

/** The 0 bp lender holding the most of `loanToken` (ties in LENDER_ORDER) and every verified lender as an alternate. */
function flashLegs(venues, balances, loanToken) {
  const ranked = LENDER_ORDER.map((id) => ({ id, bal: BigInt(balances?.[id] ?? "0") })).sort((a, b) => (b.bal > a.bal ? 1 : b.bal < a.bal ? -1 : 0));
  const primary = ranked[0];
  const flashLenders = Object.fromEntries(LENDER_ORDER.filter((id) => id !== primary.id).map((id) => [id, { provider: venues[id] }]));
  return { flash: { kind: primary.id, provider: venues[primary.id], loanToken: loanToken.address }, primaryBalance: primary.bal, flashLenders };
}

const profitFields = (token) => ({
  profitToken: token.address, profitTokenDecimals: token.decimals, profitTokenPriceUsd: "1", minProfit: (MIN_PROFIT_TOKENS * pow10(token.decimals)).toString(),
});
const uniV3Leg = (router, tokenIn, tokenOut, fee) => ({ kind: "uniV3ExactInputSingle", router, tokenIn: tokenIn.address, tokenOut: tokenOut.address, fee, recipient: "$EXECUTOR", amountOutMinimum: "0" });
const curveLeg = (pool, i, j, tokenIn, tokenOut) => ({ kind: "curveExchange", pool, i: String(i), j: String(j), tokenIn: tokenIn.address, tokenOut: tokenOut.address, minDy: "0" });

/**
 * Routes for every spec. `facts`: { venues: {chainId: {swapRouter02, MORPHO, BALANCER, UNIV4}}, pools: {opportunityId:
 * {clmmFeePips, psmTout?, psmConv?}}, lenders: {chainId: {loanToken: {MORPHO, BALANCER, UNIV4}}} } as recorded in the
 * provenance file. Returns { routes, legs, omitted }.
 */
export function buildDepegRoutes({ specs, book, facts }) {
  const routes = {};
  const legs = [];
  const omitted = [];
  for (const spec of specs) {
    const chainId = spec.chainId;
    const venues = facts.venues[String(chainId)];
    const pf = facts.pools[spec.opportunityId];
    if (!venues || !pf) {
      omitted.push({ opportunityId: spec.opportunityId, reason: "no verified venue / pool facts for this chain" });
      continue;
    }
    const router = venues.swapRouter02;
    if (spec.routeKind === "CURVE_CLMM_ARB") {
      const a = bookToken(book, chainId, spec.tokenA);
      const b = bookToken(book, chainId, spec.tokenB);
      if (a.decimals !== spec.curve.decimals[spec.curve.idxA] || b.decimals !== spec.curve.decimals[spec.curve.idxB]) throw new Error(`${spec.opportunityId}: decimals differ from the pools file`);
      const fl = flashLegs(venues, facts.lenders[String(chainId)]?.[a.address], a);
      const base = { chainId, path: "FLASH_STEPS", flash: { ...fl.flash, amount: "FROM_PLAN" }, flashLenders: fl.flashLenders, flashUsdMicroToRaw: pow10(a.decimals - 6).toString(), ...profitFields(a) };
      const { idxA, idxB, poolAddress: pool } = spec.curve;
      const dirs = {
        CURVE_TO_CLMM: [curveLeg(pool, idxA, idxB, a, b), uniV3Leg(router, b, a, pf.clmmFeePips)],
        CLMM_TO_CURVE: [uniV3Leg(router, a, b, pf.clmmFeePips), curveLeg(pool, idxB, idxA, b, a)],
      };
      for (const [direction, steps] of Object.entries(dirs)) {
        routes[`${spec.opportunityId}:${direction}`] = { direction, ...base, steps };
        legs.push({
          key: `${spec.opportunityId}:${direction}`, chainId, pair: spec.pair, borrow: `${a.symbol} (${a.decimals} dp)`, flashKind: fl.flash.kind,
          legs: steps.map((s) => (s.kind === "curveExchange"
            ? `Curve ${s.pool} exchange(i=${s.i}, j=${s.j}) ${s.tokenIn === a.address ? a.symbol : b.symbol}->${s.tokenOut === a.address ? a.symbol : b.symbol}`
            : `UniV3 ${spec.clmm.poolAddress} fee ${s.fee} via SwapRouter02 ${s.tokenIn === a.address ? a.symbol : b.symbol}->${s.tokenOut === a.address ? a.symbol : b.symbol} (zeroForOne=${s.tokenIn < s.tokenOut})`)),
        });
      }
    } else if (spec.routeKind === "PSM_DEX_ARB") {
      const stable = bookToken(book, chainId, spec.protocolStable);
      const gem = bookToken(book, chainId, spec.reserveGem);
      if (spec.psm.protocol !== "SKY_LITE_PSM" || spec.dex.kind !== "clmm_1bp") {
        omitted.push({ opportunityId: spec.opportunityId, reason: "only Sky LitePSM x UniV3 1 bp has a route template" });
        continue;
      }
      if (gem.address !== lc(spec.psm.gemAddress) || gem.decimals !== spec.psm.gemDecimals) throw new Error(`${spec.opportunityId}: gem differs from the pools file`);
      const tout = BigInt(pf.psmTout);
      const conv = BigInt(pf.psmConv);
      if (tout === LITE_PSM_HALTED || conv !== pow10(stable.decimals - gem.decimals)) {
        omitted.push({ opportunityId: spec.opportunityId, reason: `LitePSM tout ${tout === LITE_PSM_HALTED ? "HALTED" : tout} / to18ConversionFactor ${conv} do not fit the fixed buyGem template` });
        continue;
      }
      const wad = pow10(18);
      const daiIn = PSM_REDEEM_FIXED_DAI * pow10(stable.decimals);
      // buyGem pulls gemAmt*conv + floor(gemAmt*conv*tout/WAD) DAI: the largest gemAmt whose pull fits the borrowed DAI
      let gemAmt = (daiIn * wad) / ((wad + tout) * conv);
      while (gemAmt > 0n && gemAmt * conv + (gemAmt * conv * tout) / wad > daiIn) gemAmt -= 1n;
      const fl = flashLegs(venues, facts.lenders[String(chainId)]?.[stable.address], stable);
      if (fl.primaryBalance < daiIn) {
        omitted.push({ opportunityId: spec.opportunityId, reason: `no 0 bp lender held ${PSM_REDEEM_FIXED_DAI} ${stable.symbol} at generation` });
        continue;
      }
      const key = `${spec.opportunityId}:REDEEM_VIA_PSM`;
      routes[key] = {
        direction: "REDEEM_VIA_PSM", chainId, path: "FLASH_STEPS", flash: { ...fl.flash, amount: daiIn.toString() }, ...profitFields(stable),
        steps: [
          { kind: "psmBuyGem", psm: lc(spec.psm.address), inToken: stable.address, gem: gem.address, usr: "$EXECUTOR", gemAmt: gemAmt.toString(), amountIn: daiIn.toString() },
          uniV3Leg(router, gem, stable, pf.clmmFeePips),
        ],
      };
      legs.push({
        key, chainId, pair: spec.pair, borrow: `${stable.symbol} (${stable.decimals} dp), fixed ${PSM_REDEEM_FIXED_DAI}`, flashKind: fl.flash.kind,
        legs: [
          `Sky LitePSM ${lc(spec.psm.address)} buyGem(usr=$EXECUTOR, gemAmt=${gemAmt}) ${stable.symbol}->${gem.symbol} (tout ${tout}, pulls ${gemAmt * conv + (gemAmt * conv * tout) / wad} ${stable.symbol} raw)`,
          `UniV3 ${spec.dex.poolAddress} fee ${pf.clmmFeePips} via SwapRouter02 ${gem.symbol}->${stable.symbol} (zeroForOne=${gem.address < stable.address})`,
        ],
      });
      omitted.push({ opportunityId: spec.opportunityId, direction: "MINT_VIA_PSM", reason: "PSM mint (sellGem) stays off: the pools file keeps mintCapRemainingUsdMicro \"0\" (owner decision)" });
    } else {
      omitted.push({ opportunityId: spec.opportunityId, reason: `routeKind ${spec.routeKind} has no template` });
    }
  }
  return { routes: Object.fromEntries(Object.keys(routes).sort().map((k) => [k, routes[k]])), legs, omitted };
}

/** STABLE_DEPEG_TOKEN_ALLOWLIST_JSON value: every token the routes touch (depegRouteTokenAddresses), per chain. */
export function routesAllowlist(routes) {
  const byChain = {};
  for (const r of Object.values(routes)) {
    const set = (byChain[String(r.chainId)] ??= new Set());
    for (const t of depegRouteTokenAddresses(r, { executor: "0x000000000000000000000000000000000000dead" })) set.add(t);
  }
  return Object.fromEntries(Object.keys(byChain).sort((a, b) => Number(a) - Number(b)).map((c) => [c, [...byChain[c]].sort()]));
}

/** Every route must load, pass the token rules and build exactly one plan through the bot's own builder. */
export function validateRoutes(routes, allowlist) {
  const table = JSON.stringify(routes);
  const loaded = loadDepegRoutes({ STABLE_DEPEG_EXECUTION_ROUTES_JSON: table });
  const tokenAllowlist = loadDepegTokenAllowlist({ STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify(allowlist) });
  const executorByChain = new Map(Object.values(routes).map((r) => [r.chainId, "0x0000000000000000000000000000000000000ec3"]));
  for (const key of Object.keys(routes)) {
    const [opportunityId, direction] = key.split(":");
    const plan = { opportunityId, direction, chainId: routes[key].chainId, optimalFlashUsdMicro: 10_000_000_000n };
    const res = buildDepegLivePlans({ plans: [plan], acceptedIds: new Set([opportunityId]), routes: loaded, executorByChain, nativeUsdMicro: 3_000_000_000n, tokenAllowlist });
    if (res.plans.length !== 1) throw new Error(`${key} does not build: ${res.skipped[0]?.reason ?? "?"}`);
  }
}

// ---------------------------------------------------------------------------------------------------------------
// On-chain verification
// ---------------------------------------------------------------------------------------------------------------
async function fetchText(url, fetchImpl) {
  const res = await genericFetch(fetchImpl)(url, { method: "GET", signal: AbortSignal.timeout(60_000) });
  if (!res?.ok) throw new Error(`GET ${new URL(url).host} failed: HTTP ${res?.status ?? "?"}`);
  return (await res.text()).toLowerCase();
}

function makeLedger() {
  const rows = [];
  return {
    add: (reader, row) => rows.push({ chainId: reader.chainId, address: lc(row.address), role: row.role, source: row.source, blockNumber: reader.blockNumber, verifiedOn: reader.verifiedOn, checks: row.checks, usedBy: row.usedBy ?? [] }),
    rows: () => rows.sort((a, b) => a.chainId - b.chainId || (a.role < b.role ? -1 : a.role > b.role ? 1 : a.address < b.address ? -1 : 1)),
  };
}

const eq = (got, want, what) => {
  if (lc(got) !== lc(want)) throw new Error(`${what}: ${got} != ${want}`);
  return `${what}=${lc(got)}`;
};

async function verifyVenues(reader, { sdkCore, v4Docs, morphoTs, balancer, factory }, ledger) {
  const v = VENUE_HINTS[reader.chainId];
  const weth = WRAPPED_NATIVE_BY_CHAIN[reader.chainId];
  for (const [k, a] of Object.entries(v)) if (!(await reader.code(a))) throw new Error(`${k} ${a} has no code on chain ${reader.chainId}`);
  if (!sdkCore.includes(v.swapRouter02)) throw new Error("SwapRouter02 is not in Uniswap/sdk-core addresses.ts");
  ledger.add(reader, {
    address: v.swapRouter02, role: "univ3-swaprouter02", source: `Uniswap/sdk-core src/addresses.ts SWAP_ROUTER_02_ADDRESSES (${SOURCES.uniswapSdkCore})`,
    checks: ["code", eq((await reader.call(v.swapRouter02, F.factory))[0], factory, "factory()"), eq((await reader.call(v.swapRouter02, F.weth9))[0], weth, "WETH9()")],
  });
  if (!morphoTs.includes(v.MORPHO)) throw new Error("Morpho Blue is not in morpho-ts addresses.ts");
  const typehash = keccak256("EIP712Domain(uint256 chainId,address verifyingContract)");
  const domain = keccak256(Buffer.from(abiEncode(["bytes32", "uint256", "address"], [typehash, BigInt(reader.chainId), v.MORPHO]).slice(2), "hex"));
  ledger.add(reader, {
    address: v.MORPHO, role: "flash-lender-morpho-blue", source: `morpho-org/sdks morpho-ts addresses.ts blue (${SOURCES.morphoAddresses})`,
    // the 32-byte value itself is not written (the security audit reads any 0x + 64 hex literal as a possible key)
    checks: ["code", (eq((await reader.call(v.MORPHO, F.domainSeparator))[0], domain, "DOMAIN_SEPARATOR()"), `DOMAIN_SEPARATOR() = keccak256(abi.encode(EIP712Domain(uint256 chainId,address verifyingContract), ${reader.chainId}, this address))`)],
  });
  eq(balancer.Vault, v.BALANCER, "balancer-deployments Vault");
  ledger.add(reader, {
    address: v.BALANCER, role: "flash-lender-balancer-v2-vault", source: `balancer/balancer-deployments v2 20210418-vault output (${SOURCES.balancerVault(BALANCER_NETWORK[reader.chainId])})`,
    checks: ["code", eq((await reader.call(v.BALANCER, F.weth))[0], weth, "WETH()"), eq((await reader.call(v.BALANCER, F.feesCollector))[0], balancer.ProtocolFeesCollector, "getProtocolFeesCollector()")],
  });
  if (!v4Docs.includes(v.UNIV4)) throw new Error("UniV4 PoolManager is not in the Uniswap v4 deployments page");
  const owner = (await reader.call(v.UNIV4, F.owner))[0];
  if (!isAddress(owner)) throw new Error("UniV4 PoolManager owner() unreadable");
  ledger.add(reader, {
    address: v.UNIV4, role: "flash-lender-univ4-poolmanager", source: `Uniswap docs v4 deployments PoolManager (${SOURCES.uniswapV4Deployments}); also univ4_fluid_bot/fluid_live_discovery.mjs`,
    checks: ["code", `owner()=${lc(owner)}`],
  });
  return { swapRouter02: v.swapRouter02, MORPHO: v.MORPHO, BALANCER: v.BALANCER, UNIV4: v.UNIV4 };
}

async function verifyPool(reader, spec, book, factory) {
  const checks = [];
  const tok = (s) => bookToken(book, reader.chainId, s);
  const v3 = spec.routeKind === "CURVE_CLMM_ARB" ? spec.clmm.poolAddress : spec.dex.poolAddress;
  const [t0, t1] = spec.routeKind === "CURVE_CLMM_ARB" ? [tok(spec.tokenA), tok(spec.tokenB)] : [tok(spec.protocolStable), tok(spec.reserveGem)];
  checks.push(eq((await reader.call(v3, F.token0))[0], t0.address, `univ3 token0()`), eq((await reader.call(v3, F.token1))[0], t1.address, `univ3 token1()`));
  const fee = (await reader.call(v3, F.fee))[0];
  checks.push(`univ3 fee()=${fee}`, eq((await reader.call(factory, F.getPool, [t0.address, t1.address, fee]))[0], v3, `factory.getPool(token0,token1,${fee}) (SwapRouter02 resolves to the scanned pool)`));
  const facts = { clmmFeePips: fee.toString() };
  if (spec.routeKind === "CURVE_CLMM_ARB") {
    const { poolAddress: pool, idxA, idxB } = spec.curve;
    checks.push(eq((await reader.call(pool, F.coins, [BigInt(idxA)]))[0], t0.address, `curve coins(${idxA})`), eq((await reader.call(pool, F.coins, [BigInt(idxB)]))[0], t1.address, `curve coins(${idxB})`));
    const code = lc(await reader.codeHex(pool));
    if (!code.includes(CURVE_EXCHANGE_SELECTOR)) throw new Error(`${pool} bytecode has no exchange(int128,int128,uint256,uint256) selector`);
    checks.push("curve bytecode dispatches exchange(int128,int128,uint256,uint256) 0x3df02124");
    for (const [i, j, t] of [[idxA, idxB, t0], [idxB, idxA, t1]]) {
      const dy = (await reader.call(pool, F.getDy, [BigInt(i), BigInt(j), 1000n * pow10(t.decimals)]))[0];
      if (dy <= 0n) throw new Error(`${pool} get_dy(${i},${j}) is 0`);
      checks.push(`curve get_dy(${i},${j},1000 ${t.symbol})=${dy}`);
    }
  } else {
    const psm = spec.psm.address;
    checks.push(eq((await reader.call(psm, F.gem))[0], t1.address, "psm gem()"), eq((await reader.call(psm, F.dai))[0], t0.address, "psm dai()"), eq((await reader.call(psm, F.pocket))[0], spec.psm.pocketAddress, "psm pocket()"));
    const [tin, tout, conv] = [(await reader.call(psm, F.tin))[0], (await reader.call(psm, F.tout))[0], (await reader.call(psm, F.conv))[0]];
    const pocketGem = (await reader.call(t1.address, FN.balanceOf, [spec.psm.pocketAddress]))[0];
    checks.push(`psm tin()=${tin}`, `psm tout()=${tout}`, `psm to18ConversionFactor()=${conv}`, `pocket ${t1.symbol} balance=${pocketGem}`);
    Object.assign(facts, { psmTin: tin.toString(), psmTout: tout.toString(), psmConv: conv.toString() });
  }
  return { facts, checks };
}

export async function generateDepegRoutes({ rpcUrls = DEFAULT_RPC_URLS, fetchImpl = globalThis.fetch, log = () => {}, targetsDir = SCRIPT_DIR } = {}) {
  const read = (f) => JSON.parse(fs.readFileSync(path.join(targetsDir, f), "utf8"));
  const specs = read("depeg_pools.json");
  const book = read("owner_book.tokens.json");
  const proposed = read("token_allowlist.proposed.json");
  const poolsProv = read("depeg_pools.provenance.json");
  const sdkCore = await fetchText(SOURCES.uniswapSdkCore, fetchImpl);
  const v4Docs = await fetchText(SOURCES.uniswapV4Deployments, fetchImpl);
  const morphoTs = await fetchText(SOURCES.morphoAddresses, fetchImpl);
  const ledger = makeLedger();
  const facts = { venues: {}, pools: {}, lenders: {} };
  const chains = {};
  const poolChecks = [];
  for (const chainId of CHAIN_IDS) {
    const reader = await openChainReader(chainId, rpcUrls[chainId] ?? DEFAULT_RPC_URLS[chainId], { fetchImpl });
    chains[chainId] = { chainName: CHAIN_NAMES[chainId], blockNumber: reader.blockNumber, verifiedOn: reader.verifiedOn };
    log(`chain ${chainId}: pinned block ${reader.blockNumber} (${reader.verifiedOn})`);
    const factory = poolsProv.addresses.find((r) => r.chainId === chainId && r.role === "univ3-factory")?.address;
    if (!isAddress(factory)) throw new Error(`depeg_pools.provenance.json has no univ3-factory on chain ${chainId}`);
    const balancer = await fetchJson(SOURCES.balancerVault(BALANCER_NETWORK[chainId]), { fetchImpl });
    const venues = await verifyVenues(reader, { sdkCore, v4Docs, morphoTs, balancer, factory }, ledger);
    facts.venues[chainId] = venues;
    facts.lenders[chainId] = {};
    for (const spec of specs.filter((s) => s.chainId === chainId)) {
      const { facts: pf, checks } = await verifyPool(reader, spec, book, factory);
      facts.pools[spec.opportunityId] = pf;
      poolChecks.push({ opportunityId: spec.opportunityId, chainId, blockNumber: reader.blockNumber, checks });
    }
    for (const token of proposed[String(chainId)] ?? []) {
      facts.lenders[chainId][token] = {};
      for (const id of LENDER_ORDER) facts.lenders[chainId][token][id] = (await reader.call(token, FN.balanceOf, [venues[id]]))[0].toString();
    }
  }
  const { routes, legs, omitted } = buildDepegRoutes({ specs, book, facts });
  const allowlist = routesAllowlist(routes);
  for (const [c, list] of Object.entries(allowlist)) {
    for (const t of list) if (!(proposed[c] ?? []).includes(t)) throw new Error(`route token ${t} on chain ${c} is not on token_allowlist.proposed.json`);
  }
  validateRoutes(routes, allowlist);
  for (const row of ledger.rows()) row.usedBy = Object.keys(routes).filter((k) => JSON.stringify(routes[k]).includes(row.address)).sort();
  return { routes, allowlist, legs, omitted, facts, chains, ledger: ledger.rows(), poolChecks };
}

export const OWNER_ASKS = Object.freeze([
  "Arming: these routes make the 5 pools armable, nothing more. Arming still needs STABLE_DEPEG_LIVE_ARMED=1 with the owner's explicit yes, this bot's own deployed ApexAtomicFlashExecutorV3 (STABLE_DEPEG_EXECUTOR_V3_ADDRESS_1 / _42161, none exists yet) whose allowedTargets include every step target below (the Curve pools, SwapRouter02, the LitePSM), native USD prices, keys and relays.",
  "PSM mint direction: stays OFF. The pools file keeps mintCapRemainingUsdMicro \"0\", so the scanner never plans MINT_VIA_PSM and no sellGem route exists. Turning it on is an owner decision (read the ilk's remaining debt ceiling first).",
  "PSM redeem size: the LitePSM redeem route borrows a FIXED 10,000 DAI (buyGem takes a fixed gemAmt; the flash sizer skips fixed routes). A larger size, or a tout change on chain, needs a regenerated route.",
  "Profit floors: every route's on-chain minProfit is 1 token unit (1 USD at par); the signer's USD floor STABLE_DEPEG_MIN_NET_PROFIT_USD (default 2) after gas still applies on top. profitTokenPriceUsd is \"1\" for every route, including BOLD and USDe profit: within the scanner's 10 % hard breaker this misvalues at most that much.",
  "Tokens: token_allowlist.json lists exactly the tokens the routes touch (all 7 of #776's proposal). STABLE_DEPEG_TOKEN_ALLOWLIST_FILE points at it in env.example; remove a token there to stop every route that touches it.",
]);

export function renderOutputs(result) {
  const { routes, allowlist, legs, omitted, facts, chains, ledger, poolChecks } = result;
  const provenance = {
    schema: GENERATOR_SCHEMA,
    bot: "stablecoin_depeg_bot",
    envVars: { routes: "STABLE_DEPEG_EXECUTION_ROUTES_FILE", allowlist: "STABLE_DEPEG_TOKEN_ALLOWLIST_FILE" },
    files: { routes: ROUTES_FILE, allowlist: ALLOWLIST_FILE },
    regenerate: REGEN_COMMAND,
    params: { minProfitTokens: MIN_PROFIT_TOKENS.toString(), psmRedeemFixedDai: PSM_REDEEM_FIXED_DAI.toString(), lenderOrder: LENDER_ORDER },
    counts: { routes: Object.keys(routes).length, addresses: ledger.length, omitted: omitted.length },
    chains,
    addresses: ledger,
    poolChecks,
    facts,
    routeLegs: legs,
    omitted,
    ownerAsks: OWNER_ASKS,
  };
  return [
    { name: ROUTES_FILE, text: stableJson(routes) },
    { name: ALLOWLIST_FILE, text: stableJson(allowlist) },
    { name: PROVENANCE_FILE, text: stableJson(provenance) },
  ];
}

const USAGE = `usage: ${REGEN_COMMAND} [--rpc-1 URL] [--rpc-42161 URL] [--out DIR]
  read-only (eth_call / eth_getCode at one pinned block per chain); defaults to public key-free RPCs`;

export async function runCli(argv, { log = (s) => process.stdout.write(`${s}\n`), fetchImpl = globalThis.fetch } = {}) {
  const flags = parseFlags(argv, new Set(["rpc-1", "rpc-42161", "out"]));
  if (flags.help) {
    log(USAGE);
    return 0;
  }
  const rpcUrls = { ...DEFAULT_RPC_URLS };
  for (const c of CHAIN_IDS) if (flags[`rpc-${c}`]) rpcUrls[c] = flags[`rpc-${c}`];
  const result = await generateDepegRoutes({ rpcUrls, fetchImpl, log });
  const written = writeOutputs(flags.out ? path.resolve(flags.out) : SCRIPT_DIR, renderOutputs(result));
  log(`${Object.keys(result.routes).length} route(s), ${result.omitted.length} omitted; wrote ${written.length} file(s)`);
  return 0;
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href;
if (isMain) {
  runCli(process.argv.slice(2)).then((code) => {
    process.exitCode = code;
  }, (err) => {
    process.stderr.write(`generate_depeg_routes: ${err?.message ?? err}\n`);
    process.exitCode = 1;
  });
}

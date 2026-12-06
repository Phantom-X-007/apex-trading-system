#!/usr/bin/env node
/**
 * APEX W68 (Lane A) — owner route review generator for four EVM bots.
 *
 * These bots only execute an armed plan when the owner has written an execution route for that opportunity:
 *   univ4_fluid_bot       UNIV4_FLUID_EXECUTION_ROUTES_JSON    (keyed by opportunityId)
 *   oracle_rebase_bot     ORACLE_REBASE_EXECUTION_ROUTES_JSON  (keyed by opportunityId)
 *   stablecoin_depeg_bot  STABLE_DEPEG_EXECUTION_ROUTES_JSON   (keyed by opportunityId)
 *   evm_hidden_edges_bot  HIDDEN_EDGES_MORPHO_ROUTES_JSON      (keyed by Morpho marketId)
 *                         HIDDEN_EDGES_EULER_ROUTES_JSON       (keyed by Euler liability vault)
 *
 * This script turns the candidates a bot already writes (its dry-run `events.jsonl` ALERT plans, or a candidates file
 * the operator points at) into route drafts in exactly the schema the bot's loader reads, then validates every draft
 * IN-PROCESS and OFFLINE through the bot's own loader and plan builder (read-only imports, no network, no env reads,
 * no file writes by those modules). It writes a review folder; it never writes a `.env*` file, never changes bot
 * config, never signs, sends or calls an RPC. The owner reviews the table and pastes the JSON.
 *
 * Every field records where it came from: `candidate` (the bot's own plan), `bot-config` (the bot's own pools / vaults
 * file, the same JSON the bot reads), `bot-constant` (a constant exported by the bot's code), `owner-book` (an optional
 * owner-written, non-secret address book: token addresses, routers, flash providers, minProfit floors) or `derived`
 * (computed only from the fields above, e.g. "$EXECUTOR" recipients, flash scales from token decimals). A field with
 * no source is left out and the route is `needs_owner`: it is shown in the review but never written to the paste file.
 *
 * Usage:
 *   node scripts/generate_bot_routes.mjs --bot <name> [--candidates FILE] [--bot-config FILE] [--owner-book FILE]
 *                                        [--out DIR] [--force]
 *   node scripts/generate_bot_routes.mjs --all [--state-root DIR] [--owner-book FILE] [--out DIR] [--force]
 * See docs/BOT_ROUTE_GENERATOR.md for the candidate, bot-config and owner-book formats.
 */

import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { buildEvmCallPolicy, isValidAddress } from "../keepers_evm/evm_live_signer.mjs";
import { buildUniv4FluidLivePlans, loadUniv4FluidRoutes, routeV4PoolKeys, UNIV4_FLUID_LIVE_PATHS } from "../univ4_fluid_bot/univ4_fluid_live_plans.mjs";
import { buildOracleRebaseLivePlans, loadOracleRebaseRoutes } from "../oracle_rebase_bot/oracle_rebase_live_plans.mjs";
import { lintOracleRebaseV3Route } from "../oracle_rebase_bot/oracle_lag_evidence.mjs";
import { CHAIN_IDS_BY_NAME } from "../oracle_rebase_bot/rpc_safety.mjs";
import { assertDepegRouteTokens, buildDepegLivePlans, loadDepegRoutes, loadDepegTokenAllowlist } from "../stablecoin_depeg_bot/depeg_live_plans.mjs";
import { buildEulerUnwindItems, buildMorphoPreLiqPlans, evcSubAccount, loadHiddenEdgesRoutes } from "../evm_hidden_edges_bot/hidden_edges_live_plans.mjs";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
export const REPO_ROOT = path.resolve(SCRIPT_DIR, "..");
export const SCHEMA = "apex.bot_route_generator.v1";

export const BOTS = Object.freeze({
  univ4_fluid_bot: Object.freeze({ envVars: ["UNIV4_FLUID_EXECUTION_ROUTES_JSON"], botConfigName: "(none: candidates are the opportunity feed objects)" }),
  oracle_rebase_bot: Object.freeze({ envVars: ["ORACLE_REBASE_EXECUTION_ROUTES_JSON"], botConfigName: "REBASE_ARB_VAULTS_FILE" }),
  stablecoin_depeg_bot: Object.freeze({ envVars: ["STABLE_DEPEG_EXECUTION_ROUTES_JSON"], botConfigName: "STABLE_DEPEG_POOLS_FILE" }),
  evm_hidden_edges_bot: Object.freeze({ envVars: ["HIDDEN_EDGES_MORPHO_ROUTES_JSON", "HIDDEN_EDGES_EULER_ROUTES_JSON"], botConfigName: "(none)" }),
});
export const BOT_NAMES = Object.freeze(Object.keys(BOTS).sort());

/**
 * Validation-only placeholders. They are passed to the bots' builders as the armed executor / EVC / Euler owner so the
 * builders can encode the route; they are never written to any output (routes use the literal "$EXECUTOR", and the
 * Euler placeholders "$LIQUIDATOR" / "$LIABILITY_VAULT").
 */
const VALIDATION_EXECUTOR = "0x0000000000000000000000000000000000000ec3";
const VALIDATION_EVC = "0x0000000000000000000000000000000000000e7c";
const VALIDATION_EULER_OWNER = "0x0000000000000000000000000000000000000a11";
const VALIDATION_NOW_MS = 1_700_000_000_000;

const FLASH_KIND_BY_SOURCE = Object.freeze({
  MORPHO_BLUE_0BP: "MORPHO",
  MORPHO_0BP: "MORPHO",
  MORPHO: "MORPHO",
  BALANCER_VAULT_0BP: "BALANCER",
  BALANCER_0BP: "BALANCER",
  BALANCER: "BALANCER",
  AAVE_V3: "AAVE",
  AAVE: "AAVE",
  EULER_0BP: "EULER",
  EULER: "EULER",
});

const lc = (s) => String(s ?? "").toLowerCase();
const DEC_RE = /^(0|[1-9]\d{0,77})$/;
const hasOwn = (o, k) => o !== null && typeof o === "object" && Object.hasOwn(o, k);

// ---------------------------------------------------------------------------------------------------------------
// Safe input reading: never a secret, an env file or anything under state/mainnet
// ---------------------------------------------------------------------------------------------------------------
export class RouteGenError extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

/** True for a path this tool must never open or write: `.env*`, key / pem files, secret-named files, state/mainnet. */
export function isForbiddenPath(p) {
  const abs = path.resolve(String(p ?? "")).replace(/\\/g, "/").toLowerCase();
  const base = path.basename(abs);
  if (base.startsWith(".env") || base.endsWith(".key") || base.endsWith(".pem")) return true;
  if (/(private[_-]?key|secret|mnemonic|keystore)/.test(base)) return true;
  return /(^|\/)state\/mainnet(\/|$)/.test(abs);
}

function readInputFile(p, what) {
  if (isForbiddenPath(p)) throw new RouteGenError("FORBIDDEN_PATH", `${what}: refusing to open ${path.basename(p)} (env, key, secret or state/mainnet path)`);
  if (!fs.existsSync(p)) throw new RouteGenError("INPUT_MISSING", `${what}: ${p} does not exist`);
  return fs.readFileSync(p, "utf8");
}

function parseJsonText(text, what) {
  try {
    return JSON.parse(text);
  } catch {
    throw new RouteGenError("INPUT_INVALID", `${what} is not valid JSON`);
  }
}

/** Parse a candidates text: a JSON document, or JSONL (one object per line; ALERT events contribute their `plan`). */
export function parseCandidatesText(text, what = "candidates") {
  const s = String(text ?? "").trim();
  if (!s) return [];
  let docs;
  try {
    docs = [JSON.parse(s)];
  } catch {
    docs = s.split(/\r?\n/).filter((l) => l.trim()).map((l, i) => parseJsonText(l, `${what} line ${i + 1}`));
  }
  const out = [];
  const take = (o) => {
    if (!o || typeof o !== "object") return;
    if (Array.isArray(o)) return o.forEach(take);
    if (o.type === "ALERT" && o.plan && typeof o.plan === "object") return out.push({ ...o.plan, ...(o.scanner && !o.plan.scanner ? { scanner: o.scanner } : {}) });
    if (o.type !== undefined && o.plan === undefined && o.opportunityId === undefined) return; // other event types
    let container = false;
    for (const k of ["plans", "candidates", "opportunities", "univ4Opportunities", "fluidDexSpreads", "fluidVaultLiquidations"]) {
      if (Array.isArray(o[k])) {
        container = true;
        o[k].forEach(take);
      }
    }
    if (!container && (o.opportunityId !== undefined || o.kind !== undefined)) out.push(o);
  };
  docs.forEach(take);
  return out;
}

/** Numeric strings in the (JSON-serialized) plan's money fields back to BigInt, as the bots hold them in memory. */
export function revivePlan(plan) {
  const out = {};
  for (const [k, v] of Object.entries(plan ?? {})) {
    out[k] = typeof v === "string" && /(UsdMicro|UsdMicros|Wei|Raw|Bp|Bps)$/.test(k) && /^-?\d{1,78}$/.test(v) ? BigInt(v) : v;
  }
  return out;
}

const candidateId = (c) => (typeof c?.opportunityId === "string" && c.opportunityId ? c.opportunityId : null);

/** Last occurrence of each opportunityId wins (newest ALERT line); output order is sorted by id. */
function dedupeCandidates(list) {
  const byId = new Map();
  for (const c of list) {
    const id = candidateId(c);
    if (id) byId.set(id, c);
  }
  return [...byId.keys()].sort().map((id) => byId.get(id));
}

// ---------------------------------------------------------------------------------------------------------------
// Owner book (optional, non-secret): addresses and floors the owner chooses; never guessed here
// ---------------------------------------------------------------------------------------------------------------
function normAddr(v) {
  return typeof v === "string" && isValidAddress(v) ? lc(v) : null;
}

function chainBook(book, chainId) {
  const c = book?.chains?.[String(chainId)];
  return c && typeof c === "object" ? c : {};
}

/** A token by symbol (case-sensitive first, then case-insensitive) from the owner book for one chain. */
function bookToken(book, chainId, symbol) {
  const tokens = chainBook(book, chainId).tokens ?? {};
  if (!symbol) return null;
  const hit = hasOwn(tokens, symbol) ? tokens[symbol] : Object.entries(tokens).find(([k]) => lc(k) === lc(symbol))?.[1];
  if (!hit || typeof hit !== "object") return null;
  return { address: normAddr(hit.address), decimals: Number.isSafeInteger(hit.decimals) ? hit.decimals : null, priceUsd: typeof hit.priceUsd === "string" ? hit.priceUsd : null };
}

/** A token by address from the owner book (for decimals / price of an address that came from elsewhere). */
function bookTokenByAddress(book, chainId, address) {
  const tokens = chainBook(book, chainId).tokens ?? {};
  for (const [symbol, t] of Object.entries(tokens)) {
    if (t && normAddr(t.address) === lc(address)) return { symbol, ...bookToken(book, chainId, symbol) };
  }
  return null;
}

function bookMinProfit(book, chainId, token) {
  const m = chainBook(book, chainId).minProfit ?? {};
  const hit = Object.entries(m).find(([k]) => lc(k) === lc(token))?.[1];
  const s = typeof hit === "number" && Number.isSafeInteger(hit) ? String(hit) : hit;
  return typeof s === "string" && DEC_RE.test(s) && BigInt(s) > 0n ? s : null;
}

function bookAddr(book, chainId, key) {
  return normAddr(chainBook(book, chainId)[key]);
}

function bookFlashProvider(book, chainId, kind) {
  return normAddr((chainBook(book, chainId).flashProviders ?? {})[kind]);
}

// ---------------------------------------------------------------------------------------------------------------
// Route draft with field provenance
// ---------------------------------------------------------------------------------------------------------------
function newDraft({ bot, envVar, key, opportunityId, chainId, kind }) {
  return { bot, envVar, key, opportunityId, chainId, candidateKind: kind ?? null, route: {}, sources: {}, needsOwner: [], notes: [], contracts: new Set(), tokens: new Set() };
}

function setField(d, dotted, value, source) {
  const parts = dotted.split(".");
  let o = d.route;
  for (const p of parts.slice(0, -1)) {
    if (!o[p] || typeof o[p] !== "object") o[p] = {};
    o = o[p];
  }
  o[parts.at(-1)] = value;
  d.sources[dotted] = source;
}

function need(d, field, why) {
  d.needsOwner.push({ field, why });
}

/** Resolve a token symbol to an address + decimals: bot-config addresses first, then the owner book. */
function resolveToken(d, { symbol, chainId, configAddress = null, configDecimals = null, book, role }) {
  const fromBook = bookToken(book, chainId, symbol);
  const address = normAddr(configAddress) ?? fromBook?.address ?? null;
  const addrSource = normAddr(configAddress) ? "bot-config" : fromBook?.address ? "owner-book" : null;
  if (!address) need(d, `${role} (${symbol ?? "?"})`, `no address for token ${symbol ?? "?"} on chain ${chainId}: add owner-book chains.${chainId}.tokens.${symbol ?? "<SYMBOL>"}.address`);
  const decimals = Number.isSafeInteger(configDecimals) ? configDecimals : fromBook?.decimals ?? (address ? bookTokenByAddress(book, chainId, address)?.decimals ?? null : null);
  const decSource = Number.isSafeInteger(configDecimals) ? "bot-config" : decimals !== null ? "owner-book" : null;
  const priceUsd = fromBook?.priceUsd ?? (address ? bookTokenByAddress(book, chainId, address)?.priceUsd ?? null : null);
  if (address) d.tokens.add(`${symbol ?? "?"}=${address}`);
  return { symbol, address, addrSource, decimals, decSource, priceUsd };
}

/**
 * Flash kind: the candidate's / bot config's flash source when it maps to a V3 kind, else the owner-book
 * `chains.<id>.defaultFlashKind` (e.g. a scan that assumed the UniV4 singleton, which is not a V3 flash kind).
 */
function setFlash(d, { chainId, flashLoanSource, sourceLabel, loanToken, book }) {
  const mapped = hasOwn(FLASH_KIND_BY_SOURCE, String(flashLoanSource ?? "").toUpperCase()) ? FLASH_KIND_BY_SOURCE[String(flashLoanSource).toUpperCase()] : null;
  const dflt = String(chainBook(book, chainId).defaultFlashKind ?? "").toUpperCase();
  const fallback = ["MORPHO", "BALANCER", "AAVE", "EULER"].includes(dflt) ? dflt : null;
  const kind = mapped ?? fallback;
  if (mapped) setField(d, "flash.kind", kind, `${sourceLabel} (flashLoanSource ${flashLoanSource})`);
  else if (fallback) setField(d, "flash.kind", kind, `owner-book chains.${chainId}.defaultFlashKind (scan source ${flashLoanSource ?? "none"} has no V3 flash kind)`);
  else need(d, "flash.kind", `flash source ${flashLoanSource ?? "(none)"} has no V3 flash kind; set owner-book chains.${chainId}.defaultFlashKind to MORPHO, BALANCER, AAVE or EULER`);
  const provider = kind ? bookFlashProvider(book, chainId, kind) : null;
  if (provider) {
    setField(d, "flash.provider", provider, `owner-book chains.${chainId}.flashProviders.${kind}`);
    d.contracts.add(`flash ${kind}=${provider}`);
  } else need(d, "flash.provider", kind ? `add owner-book chains.${chainId}.flashProviders.${kind}` : "flash provider depends on flash.kind");
  if (loanToken.address) setField(d, "flash.loanToken", loanToken.address, loanToken.addrSource);
  setField(d, "flash.amount", "FROM_PLAN", "derived (scanner flash size x flashUsdMicroToRaw)");
}

/** raw units per scanner USD-micro: 10^(decimals-6) for a token the scanner sizes 1:1 in USD (stables). */
function setStableFlashScale(d, token) {
  if (token.decimals === null) return need(d, "flashUsdMicroToRaw", `decimals of ${token.symbol} unknown: add them to the bot config or owner book`);
  if (token.decimals < 6) return need(d, "flashUsdMicroToRaw", `${token.symbol} has ${token.decimals} decimals (< 6): no integer scale`);
  setField(d, "flashUsdMicroToRaw", (10n ** BigInt(token.decimals - 6)).toString(), `derived (10^(${token.symbol} decimals ${token.decimals} - 6); scanner sizes in token micro-units)`);
}

/** raw units per USD-micro for a priced token: floor(10^decimals / priceUsdMicro); a floor never over-borrows. */
function setPricedFlashScale(d, token) {
  if (token.decimals === null) return need(d, "flashUsdMicroToRaw", `decimals of ${token.symbol} unknown`);
  const m = /^(\d{1,30})(?:\.(\d{1,6}))?$/.exec(String(token.priceUsd ?? ""));
  if (!m) return need(d, "flashUsdMicroToRaw", `needs owner-book chains.${d.chainId}.tokens.${token.symbol}.priceUsd (decimal string) to size FROM_PLAN in raw units`);
  const priceMicro = BigInt(m[1]) * 1_000_000n + BigInt((m[2] ?? "").padEnd(6, "0"));
  const scale = priceMicro > 0n ? 10n ** BigInt(token.decimals) / priceMicro : 0n;
  if (scale <= 0n) return need(d, "flashUsdMicroToRaw", `${token.symbol} price/decimals give a zero scale`);
  setField(d, "flashUsdMicroToRaw", scale.toString(), `derived (floor(10^${token.decimals} / owner-book priceUsd ${token.priceUsd} in micro-USD)); re-check when the price moves`);
}

function setProfit(d, { token, book, pathKey = "profitToken" }) {
  if (token.address) setField(d, pathKey, token.address, token.addrSource);
  if (token.decimals !== null) setField(d, "profitTokenDecimals", token.decimals, token.decSource);
  if (token.priceUsd) setField(d, "profitTokenPriceUsd", token.priceUsd, "owner-book (token priceUsd)");
  else need(d, "profitTokenPriceUsd", `owner-book chains.${d.chainId}.tokens.${token.symbol ?? "<SYMBOL>"}.priceUsd: without it the live signer cannot value a non-native profit (PROFIT_WEI_UNKNOWN)`);
  const floor = token.address ? bookMinProfit(book, d.chainId, token.address) : null;
  if (floor) setField(d, "minProfit", floor, `owner-book chains.${d.chainId}.minProfit.${token.address}`);
  else need(d, "minProfit", `owner floor in raw ${token.symbol ?? "profit token"} units: owner-book chains.${d.chainId}.minProfit.<profitToken address>`);
}

function uniV3Step(d, { book, tokenIn, tokenOut, feePips, feeSource }) {
  const router = bookAddr(book, d.chainId, "uniV3Router");
  if (!router) need(d, "steps[].router", `owner-book chains.${d.chainId}.uniV3Router (SwapRouter02) for the CLMM leg`);
  else d.contracts.add(`uniV3Router=${router}`);
  const fee = feePips !== null && feePips !== undefined && DEC_RE.test(String(feePips)) ? String(feePips) : null;
  if (!fee) need(d, "steps[].fee", "CLMM fee tier (pips) is not in the candidate or bot config");
  const step = { kind: "uniV3ExactInputSingle", tokenIn: tokenIn.address, tokenOut: tokenOut.address, recipient: "$EXECUTOR", amountOutMinimum: "0" };
  if (router) step.router = router;
  if (fee) step.fee = fee;
  d.notes.push(`CLMM leg routes through SwapRouter02 by (tokenIn, tokenOut, fee ${fee ?? "?"}; fee from ${feeSource}); confirm it resolves to the scanned pool`);
  return step;
}

const allStepTokensKnown = (steps) => steps.every((s) => ["tokenIn", "tokenOut", "gem", "outToken", "inToken", "asset", "vault"].every((k) => !hasOwn(s, k) || (typeof s[k] === "string" && s[k])));

// ---------------------------------------------------------------------------------------------------------------
// stablecoin_depeg_bot: ATOMIC_FLASH_ARB_PLAN / ATOMIC_FLASH_PSM_PLAN (+ STABLE_DEPEG_POOLS_FILE spec)
// ---------------------------------------------------------------------------------------------------------------
function draftDepeg(plan, spec, book) {
  const chainId = Number(plan.chainId);
  const d = newDraft({ bot: "stablecoin_depeg_bot", envVar: "STABLE_DEPEG_EXECUTION_ROUTES_JSON", key: plan.opportunityId, opportunityId: plan.opportunityId, chainId, kind: plan.kind });
  if (!Number.isSafeInteger(chainId) || chainId <= 0) {
    need(d, "chainId", "the plan carries no chainId");
    return d;
  }
  setField(d, "chainId", chainId, "candidate");
  setField(d, "path", "FLASH_STEPS", "derived (every depeg plan is a flash-funded atomic arb)");
  if (!spec) d.notes.push(`no ${BOTS.stablecoin_depeg_bot.botConfigName} entry for this opportunityId: pool addresses / indices / decimals must come from the owner book or be added`);
  let steps = null;
  let borrow = null;
  if (plan.routeKind === "CURVE_CLMM_ARB") {
    const curve = spec?.curve ?? {};
    const clmm = spec?.clmm ?? {};
    const idxA = Number.isSafeInteger(curve.idxA) ? curve.idxA : 0;
    const idxB = Number.isSafeInteger(curve.idxB) ? curve.idxB : 1;
    const decs = Array.isArray(curve.decimals) ? curve.decimals : [];
    const tokenA = resolveToken(d, { symbol: spec?.tokenA ?? plan.borrowToken, chainId, configDecimals: decs[idxA] ?? clmm.decimalsA ?? clmm.decimals0, book, role: "tokenA" });
    const tokenB = resolveToken(d, { symbol: spec?.tokenB ?? plan.intermediateToken, chainId, configDecimals: decs[idxB] ?? clmm.decimalsB ?? clmm.decimals1, book, role: "tokenB" });
    borrow = tokenA;
    const pool = normAddr(curve.poolAddress);
    if (!pool) need(d, "steps[].pool", "curve.poolAddress is not in the bot config entry");
    else d.contracts.add(`curvePool=${pool}`);
    const curveLeg = (from, to, i, j) => ({ kind: "curveExchange", ...(pool ? { pool } : {}), i: String(i), j: String(j), tokenIn: from.address, tokenOut: to.address, minDy: "0" });
    const fee = clmm.feePips ?? null;
    if (normAddr(clmm.poolAddress)) d.contracts.add(`clmmPool(scanned)=${lc(clmm.poolAddress)}`);
    if (plan.direction === "CURVE_TO_CLMM") steps = [curveLeg(tokenA, tokenB, idxA, idxB), uniV3Step(d, { book, tokenIn: tokenB, tokenOut: tokenA, feePips: fee, feeSource: "bot-config clmm.feePips" })];
    else if (plan.direction === "CLMM_TO_CURVE") steps = [uniV3Step(d, { book, tokenIn: tokenA, tokenOut: tokenB, feePips: fee, feeSource: "bot-config clmm.feePips" }), curveLeg(tokenB, tokenA, idxB, idxA)];
    else need(d, "steps", `unknown CURVE_CLMM_ARB direction ${plan.direction}`);
    if (steps) d.sources.steps = "derived (plan.direction + bot-config curve pool / indices; minDy / amountOutMinimum 0: the executor's on-chain minProfit is the guard)";
  } else if (plan.routeKind === "PSM_DEX_ARB") {
    const psm = spec?.psm ?? {};
    const dex = spec?.dex ?? {};
    const gem = resolveToken(d, { symbol: spec?.reserveGem ?? plan.borrowToken, chainId, configAddress: psm.gemAddress, configDecimals: psm.gemDecimals ?? dex.decimalsGem, book, role: "reserveGem" });
    const stable = resolveToken(d, { symbol: spec?.protocolStable ?? plan.protocolStable, chainId, configDecimals: dex.decimalsStable, book, role: "protocolStable" });
    borrow = gem;
    const protocol = String(plan.psmProtocol ?? psm.protocol ?? "SKY_LITE_PSM");
    const psmAddr = normAddr(psm.address);
    if (psmAddr) d.contracts.add(`psm(${protocol})=${psmAddr}`);
    const dexLeg = (from, to) => {
      if (dex.kind === "curve_stableswap_ng") {
        const pool = normAddr(dex.poolAddress);
        if (!pool) need(d, "steps[].pool", "dex.poolAddress is not in the bot config entry");
        else d.contracts.add(`curvePool=${pool}`);
        const iFrom = from === stable ? dex.idxStable : dex.idxGem;
        const iTo = from === stable ? dex.idxGem : dex.idxStable;
        if (!Number.isSafeInteger(iFrom) || !Number.isSafeInteger(iTo)) need(d, "steps[].i/j", "dex.idxStable / dex.idxGem missing from the bot config entry");
        return { kind: "curveExchange", ...(pool ? { pool } : {}), i: String(iFrom ?? ""), j: String(iTo ?? ""), tokenIn: from.address, tokenOut: to.address, minDy: "0" };
      }
      if (dex.kind === "clmm_1bp" || plan.dexKind === "clmm_1bp") return uniV3Step(d, { book, tokenIn: from, tokenOut: to, feePips: dex.feePips ?? null, feeSource: "bot-config dex.feePips" });
      need(d, "steps[] (dex leg)", `dex kind ${dex.kind ?? plan.dexKind ?? "?"} has no generator template`);
      return null;
    };
    if (protocol !== "SKY_LITE_PSM" || psm.psmType === "gho_gsm") {
      need(d, "steps[] (psm leg)", `${protocol} is not a Sky LitePSM: the depeg route kinds psmSellGem / psmBuyGem only encode LitePSM sellGem / buyGem`);
    } else if (!psmAddr) {
      need(d, "steps[].psm", "psm.address is not in the bot config entry");
    }
    if (plan.direction === "MINT_VIA_PSM") {
      steps = [{ kind: "psmSellGem", ...(psmAddr ? { psm: psmAddr } : {}), gem: gem.address, outToken: stable.address, usr: "$EXECUTOR" }, dexLeg(stable, gem)];
    } else if (plan.direction === "REDEEM_VIA_PSM") {
      steps = [dexLeg(gem, stable), { kind: "psmBuyGem", ...(psmAddr ? { psm: psmAddr } : {}), inToken: stable.address, gem: gem.address, usr: "$EXECUTOR" }];
      need(d, "steps[1].gemAmt / steps[1].amountIn", "LitePSM buyGem takes FIXED gem / stable amounts (no live patch): the owner sizes them for this route");
    } else need(d, "steps", `unknown PSM_DEX_ARB direction ${plan.direction}`);
    if (steps) d.sources.steps = "derived (plan.direction + bot-config psm / dex; minDy / amountOutMinimum 0: the executor's on-chain minProfit is the guard)";
  } else {
    need(d, "steps", `routeKind ${plan.routeKind ?? "?"} has no generator template`);
  }
  if (borrow) {
    setFlash(d, { chainId, flashLoanSource: plan.flashLoanSource, sourceLabel: "candidate", loanToken: borrow, book });
    setStableFlashScale(d, borrow);
    setProfit(d, { token: borrow, book });
  }
  if (steps && steps.every(Boolean)) {
    d.route.steps = steps;
    if (!allStepTokensKnown(steps)) d.notes.push("some step token operands are unresolved (see needs_owner)");
  }
  return d;
}

// ---------------------------------------------------------------------------------------------------------------
// oracle_rebase_bot: LST_REBASE_ARB_PLAN (+ REBASE_ARB_VAULTS_FILE row); Pendle / oracle-lag plans need the owner
// ---------------------------------------------------------------------------------------------------------------
function draftOracleRebase(plan, row, book) {
  const chainId = Number(plan.chainId ?? CHAIN_IDS_BY_NAME[lc(plan.chain)]);
  const d = newDraft({ bot: "oracle_rebase_bot", envVar: "ORACLE_REBASE_EXECUTION_ROUTES_JSON", key: plan.opportunityId, opportunityId: plan.opportunityId, chainId, kind: plan.kind });
  if (!Number.isSafeInteger(chainId) || chainId <= 0) {
    need(d, "chainId", `plan chain ${plan.chain ?? "?"} is not a known chain name and the plan has no chainId`);
    return d;
  }
  setField(d, "chainId", chainId, plan.chainId ? "candidate" : "bot-constant (CHAIN_IDS_BY_NAME of plan.chain)");
  if (plan.kind !== "LST_REBASE_ARB_PLAN") {
    need(d, "path / flash / steps", `${plan.kind ?? "this plan"}: no generator template (Pendle router legs need raw calldata, which the KEEPERS-B-7 lint refuses; oracle-lag plans carry no venue data)`);
    return d;
  }
  setField(d, "path", "FLASH_STEPS", "derived (0 bp flash-funded rebase arb)");
  if (!row) d.notes.push(`no ${BOTS.oracle_rebase_bot.botConfigName} row for this opportunityId`);
  const vault = normAddr(row?.vaultAddress);
  const isErc4626 = String(row?.rateMethod ?? "convertToAssets") === "convertToAssets";
  if (!vault) need(d, "steps[].vault", "vaultAddress is not in the bot config row");
  else d.contracts.add(`vault=${vault}`);
  if (!isErc4626) need(d, "steps[] (vault leg)", `rateMethod ${row.rateMethod} is not ERC-4626: no deposit / redeem step kind for this vault`);
  const asset = resolveToken(d, { symbol: plan.assetSymbol ?? row?.assetSymbol, chainId, configAddress: row?.assetAddress, book, role: "asset" });
  if (vault) d.tokens.add(`${plan.vaultSymbol ?? "vault"}=${vault}`);
  const vaultTok = { symbol: plan.vaultSymbol, address: vault };
  const poolKind = String(row?.poolKind ?? "v3_slot0").toLowerCase();
  const feeBps = row?.dexSwapFeeBps;
  const feePips = poolKind === "v3_slot0" && Number.isSafeInteger(Number(feeBps)) && Number(feeBps) > 0 ? String(Number(feeBps) * 100) : null;
  if (poolKind !== "v3_slot0") need(d, "steps[] (dex leg)", `poolKind ${poolKind} has no generator template (UniV3 only)`);
  if (normAddr(row?.poolAddress)) d.contracts.add(`dexPool(scanned)=${lc(row.poolAddress)}`);
  let steps = null;
  if (plan.direction === "BUY_DEX_REDEEM_VAULT") {
    steps = [
      uniV3Step(d, { book, tokenIn: asset, tokenOut: vaultTok, feePips, feeSource: "bot-config dexSwapFeeBps x 100" }),
      { kind: "erc4626Redeem", vault, asset: asset.address, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
    ];
  } else if (plan.direction === "DEPOSIT_VAULT_SELL_DEX") {
    steps = [
      { kind: "erc4626Deposit", vault, asset: asset.address, receiver: "$EXECUTOR" },
      uniV3Step(d, { book, tokenIn: vaultTok, tokenOut: asset, feePips, feeSource: "bot-config dexSwapFeeBps x 100" }),
    ];
  } else need(d, "steps", `unknown rebase direction ${plan.direction}`);
  if (steps) {
    d.route.steps = steps;
    d.sources.steps = "derived (plan.direction + bot-config vault / pool row)";
  }
  setFlash(d, {
    chainId, flashLoanSource: plan.flashLoanSource ?? row?.flashLoanSource ?? null, sourceLabel: plan.flashLoanSource ? "candidate" : "bot-config", loanToken: asset, book,
  });
  setPricedFlashScale(d, asset);
  setProfit(d, { token: asset, book });
  return d;
}

// ---------------------------------------------------------------------------------------------------------------
// evm_hidden_edges_bot: MORPHO_PRELIQ_ALERT (key marketId), EULER_EVC_BATCH_PLAN (key liability vault)
// ---------------------------------------------------------------------------------------------------------------
function draftMorpho(plan, book) {
  const market = (book?.morphoMarkets ?? {})[plan.marketId] ?? Object.entries(book?.morphoMarkets ?? {}).find(([k]) => lc(k) === lc(plan.marketId))?.[1] ?? null;
  const chainId = Number(market?.chainId ?? CHAIN_IDS_BY_NAME[lc(plan.chain)]);
  const d = newDraft({ bot: "evm_hidden_edges_bot", envVar: "HIDDEN_EDGES_MORPHO_ROUTES_JSON", key: lc(plan.marketId), opportunityId: plan.opportunityId, chainId, kind: plan.kind });
  if (!Number.isSafeInteger(chainId) || chainId <= 0) {
    need(d, "chainId", `plan chain ${plan.chain ?? "?"} is not a known chain name`);
    return d;
  }
  setField(d, "chainId", chainId, market?.chainId ? "owner-book morphoMarkets" : "bot-constant (CHAIN_IDS_BY_NAME of plan.chain)");
  if (normAddr(plan.target)) d.contracts.add(`preLiquidation(from plan at run time)=${lc(plan.target)}`);
  if (!market) need(d, "loanToken / unwind", `the plan has no market params: add owner-book morphoMarkets.${plan.marketId}.{loanToken, collateralToken, unwindFee}`);
  const loan = market ? { symbol: "loanToken", address: normAddr(market.loanToken), addrSource: "owner-book morphoMarkets.loanToken" } : null;
  const coll = market ? { symbol: "collateralToken", address: normAddr(market.collateralToken) } : null;
  if (market && !loan.address) need(d, "loanToken", "owner-book morphoMarkets.<marketId>.loanToken is missing or invalid");
  // The bot refuses a route whose loanToken is not the market's on-chain loan token (LOAN_TOKEN_MISMATCH): say so here.
  const onChainLoan = normAddr(plan.loanToken);
  if (loan?.address && onChainLoan && onChainLoan !== loan.address) {
    need(d, "loanToken", `owner-book morphoMarkets.${plan.marketId}.loanToken ${loan.address} is not the market's on-chain loan token ${onChainLoan}`);
  }
  if (market && !coll.address) need(d, "unwind[0].tokenIn", "owner-book morphoMarkets.<marketId>.collateralToken is missing or invalid");
  if (loan?.address) {
    setField(d, "loanToken", loan.address, loan.addrSource);
    const info = bookTokenByAddress(book, chainId, loan.address);
    loan.symbol = info?.symbol ?? "loanToken";
    loan.decimals = info?.decimals ?? null;
    loan.decSource = "owner-book";
    loan.priceUsd = info?.priceUsd ?? null;
    d.tokens.add(`${loan.symbol}=${loan.address}`);
    if (loan.decimals !== null) setField(d, "profitTokenDecimals", loan.decimals, "owner-book");
    else need(d, "profitTokenDecimals", `add owner-book chains.${chainId}.tokens.<SYMBOL> for ${loan.address} with decimals`);
    if (loan.priceUsd) setField(d, "profitTokenPriceUsd", loan.priceUsd, "owner-book (token priceUsd)");
    else need(d, "profitTokenPriceUsd", "owner-book token priceUsd for the loan token (live signer PROFIT_WEI_UNKNOWN without it)");
    const floor = bookMinProfit(book, chainId, loan.address);
    if (floor) setField(d, "minProfit", floor, `owner-book chains.${chainId}.minProfit.${loan.address}`);
    else need(d, "minProfit", `owner floor in raw loan-token units: owner-book chains.${chainId}.minProfit.${loan.address}`);
  }
  if (coll?.address) d.tokens.add(`collateral=${coll.address}`);
  if (loan?.address && coll?.address) {
    const fee = market.unwindFee !== undefined ? market.unwindFee : null;
    d.route.unwind = [uniV3Step(d, { book, tokenIn: coll, tokenOut: loan, feePips: fee, feeSource: "owner-book morphoMarkets.unwindFee" })];
    d.sources.unwind = "derived (collateral -> loan token, live seized amount patched by the executor)";
  }
  return d;
}

/**
 * One Euler route per liability vault: the plans of one vault (different violators / collateral sets) merge into one
 * draft whose `collaterals` is the union of their Vault.liquidate legs (the signer refuses a leg the route does not list).
 */
function mergeEulerPlans(plans) {
  const byVault = new Map();
  for (const p of plans) {
    const k = lc(p.vault);
    const prev = byVault.get(k);
    byVault.set(k, prev
      ? { ...prev, opportunityId: `${prev.opportunityId},${p.opportunityId}`, steps: [...(prev.steps ?? []), ...(p.steps ?? [])] }
      : { ...p });
  }
  return [...byVault.keys()].sort().map((k) => byVault.get(k));
}

function draftEuler(plan, book) {
  // The bot runs ONE Euler chain (EULER_CHAIN_ID); an Euler chain name outside the bots' name map takes the owner
  // book's `eulerChainId` (the same number the owner set as EULER_CHAIN_ID).
  const named = CHAIN_IDS_BY_NAME[lc(plan.chain)];
  const chainId = Number(named ?? book?.eulerChainId);
  const vault = normAddr(plan.vault);
  const d = newDraft({ bot: "evm_hidden_edges_bot", envVar: "HIDDEN_EDGES_EULER_ROUTES_JSON", key: vault ?? String(plan.vault ?? ""), opportunityId: plan.opportunityId, chainId, kind: plan.kind });
  if (!vault) {
    need(d, "key", "the plan has no liability vault address");
    return d;
  }
  if (!Number.isSafeInteger(chainId) || chainId <= 0) {
    need(d, "chainId", `plan chain ${plan.chain ?? "?"} is not a known chain name: set owner-book eulerChainId (= EULER_CHAIN_ID)`);
    return d;
  }
  setField(d, "chainId", chainId, named ? "bot-constant (CHAIN_IDS_BY_NAME of plan.chain)" : "owner-book eulerChainId");
  d.contracts.add(`liabilityVault=${vault}`);
  const collaterals = [...new Set((plan.steps ?? []).filter((s) => s?.op === "Vault.liquidate").map((s) => normAddr(s.collateral)).filter(Boolean))].sort();
  if (!collaterals.length) need(d, "collaterals", "the plan has no Vault.liquidate collateral legs");
  else setField(d, "collaterals", collaterals, "candidate (Vault.liquidate collateral legs)");
  collaterals.forEach((c) => d.contracts.add(`collateralVault=${c}`));
  const verifier = bookAddr(book, chainId, "eulerSwapVerifier");
  if (!verifier) need(d, "items[last].verifier", `owner-book chains.${chainId}.eulerSwapVerifier (Euler SwapVerifier)`);
  else d.contracts.add(`swapVerifier=${verifier}`);
  const unwind = (book?.eulerUnwinds ?? {})[vault] ?? Object.entries(book?.eulerUnwinds ?? {}).find(([k]) => lc(k) === vault)?.[1] ?? null;
  if (!Array.isArray(unwind) || !unwind.length) {
    need(d, "items[0..n-1]", `collateral -> liability-asset unwind items (raw swapper calls / repayWithShares / disableController): owner-book eulerUnwinds.${vault}`);
  }
  const verify = { kind: "verifyDebtMax", ...(verifier ? { verifier } : {}), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0" };
  d.route.items = [...(Array.isArray(unwind) ? unwind : []), verify];
  d.sources.items = Array.isArray(unwind) && unwind.length ? "owner-book eulerUnwinds (unwind items) + derived final verifyDebtMax" : "derived final verifyDebtMax only";
  return d;
}

// ---------------------------------------------------------------------------------------------------------------
// univ4_fluid_bot: opportunity feed objects (symbols only) -> skeleton; a candidate `execution` block is validated
// ---------------------------------------------------------------------------------------------------------------
function draftUniv4(cand, book) {
  const chainId = Number(cand.execution?.chainId ?? cand.chainId ?? CHAIN_IDS_BY_NAME[lc(cand.chain || "base")]);
  const d = newDraft({ bot: "univ4_fluid_bot", envVar: "UNIV4_FLUID_EXECUTION_ROUTES_JSON", key: cand.opportunityId, opportunityId: cand.opportunityId, chainId, kind: cand.vaultId ? "FLUID_VAULT_LIQUIDATION" : cand.fluidPoolId ? "FLUID_DEX_SPREAD" : "UNIV4_OPPORTUNITY" });
  if (cand.execution && typeof cand.execution === "object") {
    for (const [k, v] of Object.entries(cand.execution)) setField(d, k, v, "candidate (execution block)");
    d.notes.push("the candidate carries its own `execution` route (the bot already uses it directly); copied here after validation so the owner can pin it");
    return d;
  }
  if (!Number.isSafeInteger(chainId) || chainId <= 0) {
    need(d, "chainId", `chain ${cand.chain ?? "?"} is not a known chain name`);
    return d;
  }
  setField(d, "chainId", chainId, cand.chainId ? "candidate" : "bot-constant (CHAIN_IDS_BY_NAME of candidate.chain)");
  const isV4 = !cand.vaultId && !cand.fluidPoolId;
  setField(d, "path", isV4 ? "UNIV4_UNLOCK" : "FLASH_STEPS", isV4 ? "derived (UniV4 hops: PoolManager unlock)" : "derived (Fluid legs: flash steps)");
  if (isV4) {
    const pm = bookAddr(book, chainId, "univ4PoolManager");
    if (pm) {
      setField(d, "poolManager", pm, `owner-book chains.${chainId}.univ4PoolManager`);
      d.contracts.add(`poolManager=${pm}`);
    } else need(d, "poolManager", `owner-book chains.${chainId}.univ4PoolManager`);
  } else {
    need(d, "flash", "Fluid feed rows name pools by label (fluidPoolId / vaultId), not address");
  }
  const settle = cand.settlementToken ?? cand.token1 ?? cand.debtSymbol ?? null;
  const tok = resolveToken(d, { symbol: settle, chainId, book, role: "profitToken" });
  setProfit(d, { token: tok, book });
  const hops = Array.isArray(cand.hops) ? cand.hops.map((h) => `${h?.tokenIn ?? "?"}->${h?.tokenOut ?? "?"}@${h?.poolId ?? h?.onChainPoolId ?? "?"}`).join(", ") : null;
  need(d, "steps", `the feed names tokens by symbol and pools by label${hops ? ` (${hops})` : ""}; V4 swap / take / settle steps need PoolKeys and fixed amounts the feed does not carry`);
  return d;
}

// ---------------------------------------------------------------------------------------------------------------
// Validation through each bot's own loader and builder (offline, in-process)
// ---------------------------------------------------------------------------------------------------------------
const plainRoute = (route) => JSON.parse(JSON.stringify(route));
const reasonOf = (err) => `${err?.code || "ERROR"}: ${String(err?.message ?? err).slice(0, 200)}`;

function validateDraft(d, plan, ctx) {
  const route = plainRoute(d.route);
  const executorByChain = new Map([[d.chainId, VALIDATION_EXECUTOR]]);
  const table = JSON.stringify({ [d.key]: route });
  try {
    if (d.bot === "univ4_fluid_bot") {
      const routes = loadUniv4FluidRoutes({ UNIV4_FLUID_EXECUTION_ROUTES_JSON: table });
      if (!UNIV4_FLUID_LIVE_PATHS.has(String(route.path))) return { ok: false, reason: `ROUTE_INVALID: path ${route.path} is not a univ4_fluid live path` };
      // Since PR #733 the builder needs the hook / OEV gate's verdict, which only the runtime scan produces. Offline we
      // stand in a passing gate over exactly the route's own V4 pools, so the route, hook-allowlist and pool-binding
      // checks still run; the real gate still has to pass at run time before anything is signed.
      const routeKeys = routeV4PoolKeys(routes.get(lc(d.key)) ?? route, { executor: VALIDATION_EXECUTOR });
      const gate = { hookSafetyPassed: true, v4Pools: routeKeys.map((k) => ({ id: k.id, hook: k.hooks, fee: k.fee })) };
      const res = buildUniv4FluidLivePlans({ candidates: [{ opportunityId: d.opportunityId }], routes, executorByChain, gateById: new Map([[d.opportunityId, gate]]) });
      return res.plans.length === 1 ? { ok: true } : { ok: false, reason: res.skipped[0]?.reason ?? "NOT_BUILT" };
    }
    if (d.bot === "oracle_rebase_bot") {
      const routes = loadOracleRebaseRoutes({ ORACLE_REBASE_EXECUTION_ROUTES_JSON: table });
      const lint = lintOracleRebaseV3Route(routes.get(lc(d.key)), { executor: VALIDATION_EXECUTOR });
      if (!lint.ok) return { ok: false, reason: `ROUTE_LINT_REFUSED: ${lint.reasons.join(",")}` };
      const res = buildOracleRebaseLivePlans({ accepted: [{ scanner: plan.scanner ?? "oracle_rebase", chainId: d.chainId, plan }], routes, executorByChain });
      return res.plans.length === 1 ? { ok: true } : { ok: false, reason: res.skipped[0]?.reason ?? "NOT_BUILT" };
    }
    if (d.bot === "stablecoin_depeg_bot") {
      const routes = loadDepegRoutes({ STABLE_DEPEG_EXECUTION_ROUTES_JSON: table });
      const tokenAllowlist = ctx.depegAllowlistJson ? loadDepegTokenAllowlist({ STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: ctx.depegAllowlistJson }) : null;
      assertDepegRouteTokens(routes.get(lc(d.key)), { executor: VALIDATION_EXECUTOR, tokenAllowlist });
      const res = buildDepegLivePlans({ plans: [plan], acceptedIds: new Set([plan.opportunityId]), routes, executorByChain, tokenAllowlist });
      return res.plans.length === 1 ? { ok: true } : { ok: false, reason: res.skipped[0]?.reason ?? "NOT_BUILT" };
    }
    if (d.envVar === "HIDDEN_EDGES_MORPHO_ROUTES_JSON") {
      const { morpho } = loadHiddenEdgesRoutes({ HIDDEN_EDGES_MORPHO_ROUTES_JSON: table });
      // `chainId` (the verified scan chain) is ignored by the builder on feat/agent-desk today and required after PR #738.
      const res = buildMorphoPreLiqPlans({ morphoPlans: [plan], routes: morpho, executorByChain, chainId: d.chainId });
      return res.plans.length === 1 ? { ok: true } : { ok: false, reason: res.skipped[0]?.reason ?? "NOT_BUILT" };
    }
    if (d.envVar === "HIDDEN_EDGES_EULER_ROUTES_JSON") {
      const { euler } = loadHiddenEdgesRoutes({ HIDDEN_EDGES_EULER_ROUTES_JSON: table });
      // The live signer's own route-table parse (eulerRoutes inside buildEvmCallPolicy) on this table.
      buildEvmCallPolicy({ config: { prefix: "HIDDEN_EDGES", chains: new Map() }, env: { HIDDEN_EDGES_EULER_ROUTES_JSON: table, EULER_CHAIN_ID: String(d.chainId) }, signerAddress: VALIDATION_EULER_OWNER });
      const r = euler.get(lc(d.key));
      const liquidator = evcSubAccount(VALIDATION_EULER_OWNER, 255);
      buildEulerUnwindItems(r.items, { liquidator, owner: VALIDATION_EULER_OWNER, liabilityVault: lc(d.key), evc: VALIDATION_EVC, collaterals: (r.collaterals ?? []).map(lc), nowMs: VALIDATION_NOW_MS });
      return { ok: true };
    }
  } catch (err) {
    return { ok: false, reason: reasonOf(err) };
  }
  return { ok: false, reason: "NO_VALIDATOR" };
}

// ---------------------------------------------------------------------------------------------------------------
// Per-bot generation
// ---------------------------------------------------------------------------------------------------------------
function indexById(rows) {
  const m = new Map();
  for (const r of Array.isArray(rows) ? rows : []) if (typeof r?.opportunityId === "string") m.set(r.opportunityId, r);
  return m;
}

/**
 * Generate drafts for one bot. `candidates` are plan / feed objects (JSON-shaped); `botConfig` is the bot's own pools /
 * vaults array (or null); `ownerBook` is the optional owner address book (or null). Returns
 * { bot, drafts: [{ ...draft, status: "ready" | "needs_owner" | "rejected", reason }], skipped, paste: { envVar: {...} } }.
 */
export function generateForBot({ bot, candidates = [], botConfig = null, ownerBook = null }) {
  if (!hasOwn(BOTS, bot)) throw new RouteGenError("BAD_ARGS", `unknown bot ${bot}`);
  const specs = indexById(botConfig);
  const book = ownerBook && typeof ownerBook === "object" ? ownerBook : {};
  const depegAllowlistJson = book.depegTokenAllowlist ? JSON.stringify(book.depegTokenAllowlist) : null;
  const drafts = [];
  const skipped = [];
  const eulerPlans = [];
  const finish = (d, plan) => {
    for (const f of ["steps", "unwind", "items"]) {
      if (d.sources[f] && d.needsOwner.some((n) => n.field.startsWith(f))) d.sources[f] = `partially derived, incomplete (see needs_owner): ${d.sources[f]}`;
    }
    if (d.needsOwner.length) {
      d.status = "needs_owner";
      d.reason = null;
    } else {
      const v = validateDraft(d, plan, { depegAllowlistJson });
      d.status = v.ok ? "ready" : "rejected";
      d.reason = v.ok ? null : v.reason;
    }
    drafts.push(d);
  };
  for (const raw of dedupeCandidates(candidates)) {
    const plan = revivePlan(raw);
    const id = plan.opportunityId;
    let d = null;
    if (bot === "stablecoin_depeg_bot") {
      if (plan.routeKind !== "CURVE_CLMM_ARB" && plan.routeKind !== "PSM_DEX_ARB") {
        skipped.push({ opportunityId: id, reason: "NOT_A_DEPEG_PLAN" });
        continue;
      }
      d = draftDepeg(plan, specs.get(id), book);
    } else if (bot === "oracle_rebase_bot") {
      if (!/_PLAN$/.test(String(plan.kind ?? ""))) {
        skipped.push({ opportunityId: id, reason: "NOT_AN_ORACLE_REBASE_PLAN" });
        continue;
      }
      d = draftOracleRebase(plan, specs.get(id), book);
    } else if (bot === "evm_hidden_edges_bot") {
      if (plan.kind === "MORPHO_PRELIQ_ALERT") {
        if (plan.level !== "READY" || plan.wouldExecute !== true) {
          skipped.push({ opportunityId: id, reason: "MORPHO_NOT_READY (the bot only executes READY plans)" });
          continue;
        }
        d = draftMorpho(plan, book);
      } else if (plan.kind === "EULER_EVC_BATCH_PLAN") {
        if (plan.wouldExecute !== true) {
          skipped.push({ opportunityId: id, reason: "EULER_NOT_EXECUTABLE" });
          continue;
        }
        eulerPlans.push(plan);
        continue;
      } else {
        skipped.push({ opportunityId: id, reason: `NO_LIVE_PATH (${plan.kind ?? "unknown kind"})` });
        continue;
      }
    } else {
      d = draftUniv4(plan, book);
    }
    finish(d, plan);
  }
  for (const plan of mergeEulerPlans(eulerPlans)) finish(draftEuler(plan, book), plan);
  // Two candidates that map to the same route key (e.g. two READY borrowers on one Morpho market) share one route.
  const paste = {};
  for (const envVar of BOTS[bot].envVars) paste[envVar] = {};
  const seen = new Map();
  for (const d of drafts.filter((x) => x.status === "ready")) {
    const k = d.key;
    const prev = seen.get(`${d.envVar}|${lc(k)}`);
    if (prev && canonicalJson(prev.route) !== canonicalJson(d.route)) {
      d.status = "rejected";
      d.reason = `DUPLICATE_ROUTE_KEY: ${k} already generated with a different route (opportunity ${prev.opportunityId})`;
      continue;
    }
    seen.set(`${d.envVar}|${lc(k)}`, d);
    paste[d.envVar][k] = plainRoute(d.route);
  }
  // Re-check every paste table as a whole through the bot's own table loader (the exact string the owner pastes).
  for (const [envVar, table] of Object.entries(paste)) {
    if (!Object.keys(table).length) continue;
    const text = canonicalJson(table);
    if (envVar === "UNIV4_FLUID_EXECUTION_ROUTES_JSON") loadUniv4FluidRoutes({ [envVar]: text });
    else if (envVar === "ORACLE_REBASE_EXECUTION_ROUTES_JSON") loadOracleRebaseRoutes({ [envVar]: text });
    else if (envVar === "STABLE_DEPEG_EXECUTION_ROUTES_JSON") loadDepegRoutes({ [envVar]: text });
    else loadHiddenEdgesRoutes({ [envVar]: text });
  }
  return { bot, drafts, skipped, paste };
}

// ---------------------------------------------------------------------------------------------------------------
// Output: canonical JSON paste files + a review table
// ---------------------------------------------------------------------------------------------------------------
/** Deterministic JSON: object keys sorted, arrays in order, no floats (non-integer numbers are refused). */
export function canonicalJson(value) {
  const norm = (v) => {
    if (typeof v === "bigint") return v.toString();
    if (typeof v === "number" && !Number.isSafeInteger(v)) throw new RouteGenError("FLOAT_REFUSED", "route values must be integers or strings");
    if (Array.isArray(v)) return v.map(norm);
    if (v && typeof v === "object") return Object.fromEntries(Object.keys(v).sort().map((k) => [k, norm(v[k])]));
    return v;
  };
  return JSON.stringify(norm(value));
}

const mdCell = (s) => String(s ?? "").replace(/\|/g, "\\|").replace(/\r?\n/g, " ");

export function renderReview(result, { inputs = {} } = {}) {
  const { bot, drafts, skipped, paste } = result;
  const count = (s) => drafts.filter((d) => d.status === s).length;
  const lines = [];
  lines.push(`# Route review — ${bot}`, "");
  lines.push(`Schema \`${SCHEMA}\`. Generated offline by \`scripts/generate_bot_routes.mjs\`; nothing here is armed, signed or sent.`);
  lines.push("The owner reviews every row, then pastes the JSON file into the named variable. Only `ready` routes are in the paste file.", "");
  for (const [k, v] of Object.entries(inputs)) lines.push(`- ${k}: \`${v}\``);
  lines.push(`- ready: ${count("ready")}, needs_owner: ${count("needs_owner")}, rejected by the bot's validator: ${count("rejected")}, skipped candidates: ${skipped.length}`, "");
  for (const [envVar, table] of Object.entries(paste)) {
    const n = Object.keys(table).length;
    lines.push(`## ${envVar}`, "", n ? `${n} route(s) in \`${bot}.${envVar}.json\` (paste the file's single line as the variable's value; merge with routes you already have).` : "No ready routes: no paste file written.", "");
  }
  lines.push("## Routes", "");
  lines.push("| opportunity id | route key | variable | chain | status | contracts touched | tokens | needs_owner / reason |");
  lines.push("| --- | --- | --- | --- | --- | --- | --- | --- |");
  for (const d of drafts) {
    const why = d.status === "rejected" ? d.reason : d.needsOwner.map((n) => `${n.field}: ${n.why}`).join("; ");
    lines.push(`| ${mdCell(d.opportunityId)} | ${mdCell(d.key)} | ${d.envVar} | ${mdCell(d.chainId)} | ${d.status} | ${mdCell([...d.contracts].sort().join(", "))} | ${mdCell([...d.tokens].sort().join(", "))} | ${mdCell(why)} |`);
  }
  lines.push("", "## Field sources", "");
  for (const d of drafts) {
    lines.push(`### ${mdCell(d.key)} (${d.status})`, "");
    lines.push("| field | source |", "| --- | --- |");
    for (const k of Object.keys(d.sources).sort()) lines.push(`| ${mdCell(k)} | ${mdCell(d.sources[k])} |`);
    for (const n of d.needsOwner) lines.push(`| ${mdCell(n.field)} | **needs_owner**: ${mdCell(n.why)} |`);
    if (d.notes.length) lines.push("", ...d.notes.map((n) => `- ${n}`));
    if (d.status !== "ready") lines.push("", "Draft (not in the paste file):", "", "```json", canonicalJson({ [d.key]: d.route }), "```");
    lines.push("");
  }
  if (skipped.length) {
    lines.push("## Skipped candidates", "", "| opportunity id | reason |", "| --- | --- |");
    for (const s of skipped) lines.push(`| ${mdCell(s.opportunityId)} | ${mdCell(s.reason)} |`);
    lines.push("");
  }
  return `${lines.join("\n")}\n`;
}

function reviewJson(result) {
  return {
    schema: SCHEMA,
    bot: result.bot,
    routes: result.drafts.map((d) => ({
      opportunityId: d.opportunityId, key: d.key, envVar: d.envVar, chainId: d.chainId, candidateKind: d.candidateKind, status: d.status,
      reason: d.reason, needsOwner: d.needsOwner, sources: d.sources, notes: d.notes, contracts: [...d.contracts].sort(), tokens: [...d.tokens].sort(), route: d.route,
    })),
    skipped: result.skipped,
  };
}

/** The files a bot's review produces: [{ name, text }]. Paste files only for variables with at least one ready route. */
export function reviewFiles(result, opts = {}) {
  const files = [
    { name: `${result.bot}.review.md`, text: renderReview(result, opts) },
    { name: `${result.bot}.review.json`, text: `${JSON.stringify(JSON.parse(canonicalJson(reviewJson(result))), null, 2)}\n` },
  ];
  for (const [envVar, table] of Object.entries(result.paste)) {
    if (Object.keys(table).length) files.push({ name: `${result.bot}.${envVar}.json`, text: `${canonicalJson(table)}\n` });
  }
  return files;
}

/** Write review files; refuses to overwrite any existing file without `force`, and never writes an env file. */
export function writeReviewFiles(outDir, files, { force = false } = {}) {
  if (isForbiddenPath(outDir)) throw new RouteGenError("FORBIDDEN_PATH", "refusing to write into an env / key / state/mainnet path");
  for (const f of files) {
    if (isForbiddenPath(path.join(outDir, f.name)) || f.name.startsWith(".env")) throw new RouteGenError("FORBIDDEN_PATH", `refusing to write ${f.name}`);
  }
  const existing = files.map((f) => path.join(outDir, f.name)).filter((p) => fs.existsSync(p));
  if (existing.length && !force) throw new RouteGenError("WOULD_OVERWRITE", `refusing to overwrite ${existing.length} file(s) (pass --force): ${existing.map((p) => path.basename(p)).join(", ")}`);
  fs.mkdirSync(outDir, { recursive: true });
  for (const f of files) fs.writeFileSync(path.join(outDir, f.name), f.text, "utf8");
  return files.map((f) => path.join(outDir, f.name));
}

// ---------------------------------------------------------------------------------------------------------------
// CLI
// ---------------------------------------------------------------------------------------------------------------
const USAGE = `usage: node scripts/generate_bot_routes.mjs (--bot <${BOT_NAMES.join("|")}> | --all)
  [--candidates FILE]   bot dry-run events.jsonl / plans JSON / opportunity feed (with --bot; default <state-root>/<bot>/events.jsonl)
  [--state-root DIR]    where the bots' dry-run state lives (default state/paper)
  [--bot-config FILE]   the bot's own pools / vaults JSON array (STABLE_DEPEG_POOLS_FILE, REBASE_ARB_VAULTS_FILE); with --bot
  [--owner-book FILE]   optional owner address book (docs/BOT_ROUTE_GENERATOR.md); never an env or key file
  [--out DIR]           review folder (default state/route_review); existing files need --force
  [--force]             overwrite existing review files`;

export function parseArgs(argv) {
  const out = { bot: null, all: false, candidates: null, stateRoot: null, botConfig: null, ownerBook: null, out: null, force: false, help: false };
  const val = (i, flag) => {
    const v = argv[i + 1];
    if (v === undefined || v.startsWith("--")) throw new RouteGenError("BAD_ARGS", `${flag} needs a value`);
    return v;
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--help" || a === "-h") out.help = true;
    else if (a === "--all") out.all = true;
    else if (a === "--force") out.force = true;
    else if (a === "--bot") out.bot = val(i++, a);
    else if (a === "--candidates") out.candidates = val(i++, a);
    else if (a === "--state-root") out.stateRoot = val(i++, a);
    else if (a === "--bot-config") out.botConfig = val(i++, a);
    else if (a === "--owner-book") out.ownerBook = val(i++, a);
    else if (a === "--out") out.out = val(i++, a);
    else throw new RouteGenError("BAD_ARGS", `unknown argument ${a.slice(0, 40)}`);
  }
  if (out.help) return out;
  if (out.all === Boolean(out.bot)) throw new RouteGenError("BAD_ARGS", "pass exactly one of --bot <name> or --all");
  if (out.bot && !hasOwn(BOTS, out.bot)) throw new RouteGenError("BAD_ARGS", `unknown bot ${out.bot}; one of ${BOT_NAMES.join(", ")}`);
  if (out.all && (out.candidates || out.botConfig)) throw new RouteGenError("BAD_ARGS", "--candidates / --bot-config go with --bot (with --all each bot reads <state-root>/<bot>/events.jsonl)");
  return out;
}

const sha256 = (text) => createHash("sha256").update(text).digest("hex");

export function runCli(argv, { cwd = process.cwd(), log = (s) => process.stdout.write(`${s}\n`) } = {}) {
  const args = parseArgs(argv);
  if (args.help) {
    log(USAGE);
    return { exitCode: 0, written: [] };
  }
  const abs = (p) => path.resolve(cwd, p);
  const stateRoot = args.stateRoot ? abs(args.stateRoot) : path.join(REPO_ROOT, "state", "paper");
  const outDir = args.out ? abs(args.out) : path.join(REPO_ROOT, "state", "route_review");
  let ownerBook = null;
  const inputs = {};
  if (args.ownerBook) {
    const text = readInputFile(abs(args.ownerBook), "--owner-book");
    ownerBook = parseJsonText(text, "--owner-book");
    inputs["owner book sha256"] = sha256(text);
  }
  const bots = args.all ? BOT_NAMES : [args.bot];
  const plannedFiles = [];
  const summaries = [];
  for (const bot of bots) {
    const candPath = args.candidates ? abs(args.candidates) : path.join(stateRoot, bot, "events.jsonl");
    const botInputs = { ...inputs };
    let candidates = [];
    if (fs.existsSync(candPath) || args.candidates) {
      const text = readInputFile(candPath, "--candidates");
      candidates = parseCandidatesText(text, path.basename(candPath));
      botInputs["candidates sha256"] = sha256(text);
    } else {
      botInputs.candidates = `none (${path.relative(REPO_ROOT, candPath).replace(/\\/g, "/")} not found; pass --candidates)`;
    }
    let botConfig = null;
    if (args.botConfig) {
      const text = readInputFile(abs(args.botConfig), "--bot-config");
      botConfig = parseJsonText(text, "--bot-config");
      if (!Array.isArray(botConfig)) throw new RouteGenError("INPUT_INVALID", "--bot-config must be the bot's JSON array (pools / vaults file)");
      botInputs[`${BOTS[bot].botConfigName} sha256`] = sha256(text);
    }
    const result = generateForBot({ bot, candidates, botConfig, ownerBook });
    plannedFiles.push(...reviewFiles(result, { inputs: botInputs }));
    const c = (s) => result.drafts.filter((d) => d.status === s).length;
    summaries.push(`${bot}: ready ${c("ready")}, needs_owner ${c("needs_owner")}, rejected ${c("rejected")}, skipped ${result.skipped.length}`);
  }
  const written = writeReviewFiles(outDir, plannedFiles, { force: args.force });
  summaries.forEach((s) => log(s));
  log(`wrote ${written.length} file(s) to ${outDir}`);
  return { exitCode: 0, written };
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href;
if (isMain) {
  try {
    process.exitCode = runCli(process.argv.slice(2)).exitCode;
  } catch (err) {
    process.stderr.write(`generate_bot_routes: ${err?.code ?? "ERROR"}: ${err?.message ?? err}\n`);
    process.exitCode = err instanceof RouteGenError ? 2 : 1;
  }
}

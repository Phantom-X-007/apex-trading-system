#!/usr/bin/env node
/**
 * APEX W69 (Lane B data) — generator for the keepers_evm Curve PegKeeperV2 pool rows (KEEPER_PEGKEEPER_POOLS_FILE, or
 * the same array pasted into KEEPER_PEGKEEPER_POOLS_JSON).
 *
 * Writes, next to this script (or --out DIR):
 *   pegkeeper_pools.json              the JSON array scanPegKeepersV2() reads: { id, address, decimals, rewardTokenPriceUsd,
 *                                     lpTokenAddress }
 *   pegkeeper_pools.provenance.json   every address: chain id, role, source, block number, verification date, checks; the
 *                                     owner asks
 *
 * Discovery is entirely on chain (Ethereum, one pinned block), starting from the crvUSD token anchor (Uniswap / CoinGecko
 * token lists + symbol() / decimals(), shared with the depeg generator):
 *   crvUSD.minter() = ControllerFactory (factory.stablecoin() must be crvUSD) -> factory.controllers(i) for
 *   i < n_collaterals() -> controller.monetary_policy() -> policy.peg_keepers(i) until the zero address.
 * Each PegKeeper is then checked with the exact reads the keeper scans (estimate_caller_profit(), last_change(),
 * action_delay(), debt(): PEG_KEEPER_SELECTORS in pegkeeper_v2.mjs) plus pool(), regulator(), caller_share(), and its pool
 * is checked to hold crvUSD and to be an 18-decimal LP token.
 *
 * Read-only (eth_chainId / eth_blockNumber / eth_getBlockByNumber / eth_getCode / eth_call only). Regenerate:
 *   node keepers_evm/targets/generate_pegkeeper_targets.mjs [--rpc-1 URL] [--action-delay 0xPegKeeper=seconds,...] [--out DIR]
 * --action-delay is the owner's value for a PegKeeper with no action_delay() getter (written as the row's actionDelayS);
 * without it such a PegKeeper is left out and listed, never given a guessed delay.
 */

import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import {
  DEFAULT_RPC_URLS, FN, GENERATOR_SCHEMA, defineFn, fetchJson, isAddress, lc, openChainReader, parseFlags, stableJson, writeOutputs,
} from "../../stablecoin_depeg_bot/targets/target_gen_common.mjs";
import { SOURCES, TOKEN_ANCHORS, tokenListHas } from "../../stablecoin_depeg_bot/targets/generate_depeg_targets.mjs";
import { PEG_KEEPER_SELECTORS } from "../pegkeeper_v2.mjs";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
export const POOLS_FILE = "pegkeeper_pools.json";
export const PROVENANCE_FILE = "pegkeeper_pools.provenance.json";
export const REGEN_COMMAND = "node keepers_evm/targets/generate_pegkeeper_targets.mjs";
export const MAX_PEG_KEEPERS_PER_POLICY = 32;
/** Conservative reward valuation: the Curve LP token is valued at 1 USD (its virtual price is >= 1; recorded per row). */
export const DEFAULT_REWARD_TOKEN_PRICE_USD = "1";

export const F = Object.freeze({
  minter: defineFn("minter()", [], ["address"]),
  stablecoin: defineFn("stablecoin()", [], ["address"]),
  nCollaterals: defineFn("n_collaterals()", [], ["uint256"]),
  controllers: defineFn("controllers(uint256)", ["uint256"], ["address"]),
  monetaryPolicy: defineFn("monetary_policy()", [], ["address"]),
  pegKeepers: defineFn("peg_keepers(uint256)", ["uint256"], ["address"]),
  pool: defineFn("pool()", [], ["address"]),
  regulator: defineFn("regulator()", [], ["address"]),
  estimateCallerProfit: defineFn("estimate_caller_profit()", [], ["uint256"]),
  lastChange: defineFn("last_change()", [], ["uint256"]),
  actionDelay: defineFn("action_delay()", [], ["uint256"]),
  debt: defineFn("debt()", [], ["uint256"]),
  callerShare: defineFn("caller_share()", [], ["uint256"]),
  coins: defineFn("coins(uint256)", ["uint256"], ["address"]),
  virtualPrice: defineFn("get_virtual_price()", [], ["uint256"]),
});

/** The keeper's own selectors must be the ones verified here (a renamed getter would silently verify the wrong call). */
export function assertSelectorsMatchKeeper() {
  const pairs = [
    ["estimateCallerProfit", F.estimateCallerProfit], ["lastChange", F.lastChange], ["actionDelay", F.actionDelay], ["debt", F.debt], ["callerShare", F.callerShare],
  ];
  for (const [k, fn] of pairs) {
    if (PEG_KEEPER_SELECTORS[k] !== fn.selector) throw new Error(`selector mismatch for ${k}: keeper ${PEG_KEEPER_SELECTORS[k]} vs ${fn.selector}`);
  }
}

async function pairedSymbol(r, pool, crvusd) {
  const [c0, c1] = await Promise.all([0n, 1n].map((i) => r.tryCall(pool, F.coins, [i])));
  const other = [c0, c1].map((c) => (c.ok ? lc(c.value[0]) : null)).find((a) => a && a !== crvusd);
  return other ? `${(await r.symbol(other)) ?? "?"} ${other}` : "?";
}

const idPart = (s) => String(s).toLowerCase().replace(/[^a-z0-9]/g, "");

/** A pool row exactly as KEEPER_PEGKEEPER_POOLS_JSON / scanPegKeepersV2 reads it. */
export function pegKeeperRow({ pegKeeper, pool, otherSymbol, lpDecimals, actionDelayS = null }) {
  const row = { id: `crvusd-pegkeeper-${idPart(otherSymbol)}-${lc(pegKeeper).slice(2, 8)}`, address: lc(pegKeeper), decimals: lpDecimals, rewardTokenPriceUsd: DEFAULT_REWARD_TOKEN_PRICE_USD, lpTokenAddress: lc(pool) };
  if (actionDelayS !== null) row.actionDelayS = actionDelayS;
  return row;
}

/** --action-delay 0xPegKeeper=900[,0x...=900]: owner-supplied fallback delays for PegKeepers without action_delay(). */
export function parseActionDelays(raw) {
  const out = new Map();
  for (const item of String(raw ?? "").split(",").map((x) => x.trim()).filter(Boolean)) {
    const m = /^(0x[0-9a-fA-F]{40})=([1-9][0-9]{0,6})$/.exec(item);
    if (!m) throw new Error(`--action-delay entries are 0xPegKeeper=seconds (got ${item.slice(0, 60)})`);
    out.set(lc(m[1]), m[2]);
  }
  return out;
}

export async function generatePegKeeperTargets({ rpcUrl = DEFAULT_RPC_URLS[1], actionDelays = new Map(), fetchImpl = globalThis.fetch, log = () => {} } = {}) {
  assertSelectorsMatchKeeper();
  const r = await openChainReader(1, rpcUrl, { fetchImpl });
  log(`chain 1: pinned block ${r.blockNumber} (${r.verifiedOn})`);
  const addresses = [];
  const add = (row) => addresses.push({ chainId: 1, blockNumber: r.blockNumber, verifiedOn: r.verifiedOn, ...row, address: lc(row.address) });

  // crvUSD anchor (same anchor, lists and checks as the depeg generator)
  const anchor = TOKEN_ANCHORS[1].find((t) => t.symbol === "crvUSD");
  const cg = await fetchJson(SOURCES.coingeckoTokenList(1), { fetchImpl });
  if (!tokenListHas(cg, 1, anchor.address, ["crvUSD"])) throw new Error("crvUSD anchor is not in the CoinGecko token list");
  const crvusd = lc(anchor.address);
  if (!(await r.code(crvusd))) throw new Error("crvUSD has no code");
  const sym = await r.symbol(crvusd);
  const dec = Number((await r.call(crvusd, FN.decimals))[0]);
  if (sym !== "crvUSD" || dec !== 18) throw new Error(`crvUSD anchor answered symbol ${sym} decimals ${dec}`);
  add({ address: crvusd, role: "token", source: `token anchor (${SOURCES.coingeckoTokenList(1)})`, checks: ["code", `symbol()=${sym}`, `decimals()=${dec}`] });

  // crvUSD.minter() -> ControllerFactory -> controllers -> monetary policies
  const factory = lc((await r.call(crvusd, F.minter))[0]);
  if (lc((await r.call(factory, F.stablecoin))[0]) !== crvusd) throw new Error("ControllerFactory.stablecoin() is not crvUSD");
  const n = Number((await r.call(factory, F.nCollaterals))[0]);
  add({ address: factory, role: "crvusd-controller-factory", source: "crvUSD.minter()", checks: ["code", "stablecoin()=crvUSD", `n_collaterals()=${n}`] });
  const policies = new Map();
  for (let i = 0; i < n; i++) {
    const controller = lc((await r.call(factory, F.controllers, [BigInt(i)]))[0]);
    const policy = lc((await r.call(controller, F.monetaryPolicy))[0]);
    if (!isAddress(policy)) throw new Error(`controller ${controller} has no monetary policy`);
    if (!policies.has(policy)) policies.set(policy, []);
    policies.get(policy).push(controller);
  }
  const pkPolicies = new Map();
  for (const [policy, controllers] of [...policies].sort()) {
    const listed = [];
    for (let i = 0; i < MAX_PEG_KEEPERS_PER_POLICY; i++) {
      const got = await r.tryCall(policy, F.pegKeepers, [BigInt(i)]);
      if (!got.ok || !isAddress(got.value[0])) break;
      listed.push(lc(got.value[0]));
    }
    add({ address: policy, role: "crvusd-monetary-policy", source: `monetary_policy() of ${controllers.length} crvUSD controller(s) from ControllerFactory.controllers(i)`, checks: ["code", `peg_keepers(0..${listed.length - 1}) listed, then the zero address`], controllers: controllers.sort() });
    for (const pk of listed) pkPolicies.set(pk, [...(pkPolicies.get(pk) ?? []), policy]);
  }

  // each PegKeeper: the keeper's own reads, plus pool / regulator
  const rows = [];
  const excluded = [];
  for (const [pk, fromPolicies] of [...pkPolicies].sort()) {
    const reads = {};
    for (const k of ["pool", "regulator", "estimateCallerProfit", "lastChange", "actionDelay", "debt", "callerShare"]) reads[k] = await r.tryCall(pk, F[k]);
    const unreadable = Object.entries(reads).filter(([, v]) => !v.ok).map(([k]) => k);
    // action_delay() is the one read the keeper can replace (pool row actionDelayS), and only with an owner value.
    const ownerDelay = actionDelays.get(pk) ?? null;
    const onlyDelayMissing = unreadable.length === 1 && unreadable[0] === "actionDelay";
    if (!(await r.code(pk)) || (unreadable.length && !(onlyDelayMissing && ownerDelay))) {
      const poolInfo = reads.pool.ok ? ` (pool ${lc(reads.pool.value[0])}, paired with ${await pairedSymbol(r, lc(reads.pool.value[0]), crvusd)})` : "";
      const hint = onlyDelayMissing ? ": no action_delay() getter; the keeper skips it (ACTION_DELAY_UNREADABLE) unless the row carries an owner actionDelayS (regenerate with --action-delay <PegKeeper>=<seconds>)" : "";
      excluded.push({ chainId: 1, address: pk, what: `crvUSD PegKeeper${poolInfo}`, reason: `${unreadable.join(", ") || "code"} unreadable${hint}`, listedBy: fromPolicies });
      continue;
    }
    const pool = lc(reads.pool.value[0]);
    const [c0, c1] = [lc((await r.call(pool, F.coins, [0n]))[0]), lc((await r.call(pool, F.coins, [1n]))[0])];
    const other = c0 === crvusd ? c1 : c1 === crvusd ? c0 : null;
    if (!other) {
      excluded.push({ chainId: 1, address: pk, what: "crvUSD PegKeeper", reason: `pool ${pool} does not hold crvUSD` });
      continue;
    }
    const otherSymbol = (await r.symbol(other)) ?? "unknown";
    const lpDecimals = Number((await r.call(pool, FN.decimals))[0]);
    const supply = (await r.call(pool, FN.totalSupply))[0];
    const vp = await r.tryCall(pool, F.virtualPrice);
    if (lpDecimals !== 18) {
      excluded.push({ chainId: 1, address: pk, what: "crvUSD PegKeeper", reason: `LP token decimals ${lpDecimals} != 18` });
      continue;
    }
    const row = pegKeeperRow({ pegKeeper: pk, pool, otherSymbol, lpDecimals, actionDelayS: onlyDelayMissing ? Number(ownerDelay) : null });
    rows.push(row);
    add({
      address: pk, role: "crvusd-pegkeeper-v2", source: `peg_keepers(i) of monetary polic${fromPolicies.length > 1 ? "ies" : "y"} ${fromPolicies.join(", ")}`, usedBy: [row.id],
      checks: ["code", `pool()=${pool}`, `regulator()=${lc(reads.regulator.value[0])}`, `estimate_caller_profit()=${reads.estimateCallerProfit.value[0]}`, `last_change()=${reads.lastChange.value[0]}`, reads.actionDelay.ok ? `action_delay()=${reads.actionDelay.value[0]}` : `action_delay() absent: actionDelayS ${ownerDelay} from the owner (--action-delay)`, `debt()=${reads.debt.value[0]}`, `caller_share()=${reads.callerShare.value[0]}`],
    });
    add({
      address: pool, role: "curve-pool-lp-token", source: `PegKeeper(${pk}).pool()`, usedBy: [row.id],
      checks: ["code", `coins(0)=${c0}`, `coins(1)=${c1}`, `decimals()=${lpDecimals}`, `totalSupply()=${supply}`, vp.ok ? `get_virtual_price()=${vp.value[0]}` : "get_virtual_price() unreadable"],
      pairedToken: { address: other, symbol: otherSymbol },
    });
  }
  rows.sort((a, b) => (a.id < b.id ? -1 : 1));
  return { rows, addresses, excluded, chain: { chainName: "ethereum", blockNumber: r.blockNumber, verifiedOn: r.verifiedOn } };
}

export const OWNER_ASKS = Object.freeze([
  "Trade vs watch: the row schema has no watch-only flag. Disarmed, every row is scanned and simulated only. Armed, the live signer allows PegKeeperV2.update() on every row's address (evm_live_signer KEEPER policy), so remove a row to stop acting on that PegKeeper.",
  "Reward valuation: rewardTokenPriceUsd is \"1\" for every row (the LP token's get_virtual_price() is >= 1, recorded in the provenance), which slightly undervalues the caller reward. Keep it or set your own valuation.",
  "PegKeepers without an action_delay() getter (listed under excluded, with their pools): the keeper can only scan them with an owner-set actionDelayS. Confirm the contract's ACTION_DELAY constant from its verified source and regenerate with --action-delay <PegKeeper>=<seconds>.",
  "Size / profit caps: unchanged. KEEPER_PEG_MIN_PROFIT_USD (2.00), KEEPER_ETH_MAX_GAS_GWEI and the rolling revert-gas breaker in env.example still gate every update().",
]);

export function renderOutputs(result) {
  const provenance = {
    schema: GENERATOR_SCHEMA,
    bot: "keepers_evm",
    envVar: "KEEPER_PEGKEEPER_POOLS_FILE (or the same array in KEEPER_PEGKEEPER_POOLS_JSON)",
    file: POOLS_FILE,
    regenerate: REGEN_COMMAND,
    counts: { rows: result.rows.length, addresses: result.addresses.length, excluded: result.excluded.length },
    chains: { 1: result.chain },
    addresses: result.addresses,
    excluded: result.excluded,
    notIncluded: ["Base (8453) and Arbitrum (42161): crvUSD there is a bridged token with no ControllerFactory or PegKeepers; the keeper scans PegKeepers on chain 1 only."],
    ownerAsks: OWNER_ASKS,
  };
  return [
    { name: POOLS_FILE, text: stableJson(result.rows) },
    { name: PROVENANCE_FILE, text: stableJson(provenance) },
  ];
}

export async function runCli(argv, { log = (s) => process.stdout.write(`${s}\n`), fetchImpl = globalThis.fetch } = {}) {
  const flags = parseFlags(argv, new Set(["rpc-1", "out", "action-delay"]));
  if (flags.help) {
    log(`usage: ${REGEN_COMMAND} [--rpc-1 URL] [--action-delay 0xPegKeeper=seconds,...] [--out DIR]  (read-only; defaults to a public key-free RPC)`);
    return 0;
  }
  const result = await generatePegKeeperTargets({ rpcUrl: flags["rpc-1"] ?? DEFAULT_RPC_URLS[1], actionDelays: parseActionDelays(flags["action-delay"]), fetchImpl, log });
  const written = writeOutputs(flags.out ? path.resolve(flags.out) : SCRIPT_DIR, renderOutputs(result));
  log(`${result.rows.length} PegKeeper row(s), ${result.excluded.length} excluded; wrote ${written.length} file(s)`);
  return 0;
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href;
if (isMain) {
  runCli(process.argv.slice(2)).then((code) => {
    process.exitCode = code;
  }, (err) => {
    process.stderr.write(`generate_pegkeeper_targets: ${err?.message ?? err}\n`);
    process.exitCode = 1;
  });
}

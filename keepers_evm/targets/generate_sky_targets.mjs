#!/usr/bin/env node
/**
 * APEX W69 (Lane B data) — generator for the keepers_evm Sky (Maker) targets: KEEPER_SKY_DOG_ADDRESS /
 * KEEPER_SKY_VAT_ADDRESS / KEEPER_SKY_SPOTTER_ADDRESS and the clipper rows (KEEPER_SKY_CLIPPERS_FILE, or the same array
 * pasted into KEEPER_SKY_CLIPPERS_JSON).
 *
 * Writes, next to this script (or --out DIR):
 *   sky_clippers.json             the JSON array the keeper reads (evm_live_signer.parseSkyClippers): { ilk, clipper,
 *                                 chainlogKey }; each row lets discovery list that clipper's auctions (Clipper.list())
 *                                 and, armed, lets the signer call Clipper.redo on it (chain 1)
 *   sky_clippers.provenance.json  every address (chain id, role, source, block, date, checks), the Dog / Vat / Spotter
 *                                 values for env.example, every clipper left out and why, and the owner asks
 *
 * Discovery is on chain (Ethereum, one pinned block), from the pinned Sky ChainLog (the same anchor and checks as the
 * depeg generator: getAddress("CHANGELOG") is itself, and chainlog.sky.money agrees on every address used):
 *   MCD_DOG, MCD_VAT, MCD_SPOT; then every ChainLog key MCD_CLIP_<ILK> (not MCD_CLIP_CALC_*) and LOCKSTAKE_CLIP from
 *   ChainLog.list(). Each clipper must pass, at the pinned block: code; Clipper.ilk() names an ilk whose ChainLog key is
 *   this one; Dog.ilks(ilk).clip == clipper (the Dog liquidates the ilk through it today); Clipper.dog() == Dog,
 *   Clipper.vat() == Vat, Clipper.spotter() == Spotter; the scanner's own reads answer (tip, chip, chost, tail, cusp,
 *   list, count; selectors asserted equal to sky_bark_redo SKY_SELECTORS); sales(0) is the 6-word layout the scanner's
 *   decodeClipperSale reads; stopped() < 2 (redo allowed); Dog.ilks(ilk).hole > 0 (liquidations on); Vat.ilks(ilk) debt
 *   (Art * rate) at or above --min-debt-dai. The survivors are ranked by debt and capped at 16 (the clippers discovery
 *   lists per cycle and the validator's row limit).
 *
 * Read-only (eth_chainId / eth_blockNumber / eth_getBlockByNumber / eth_getCode / eth_call only, through the depeg bot's
 * rpc_safety.makeRpc allowlist). No key is read, nothing is signed or sent. Regenerate:
 *   node keepers_evm/targets/generate_sky_targets.mjs [--rpc-1 URL] [--min-debt-dai 100000] [--out DIR]
 */

import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import {
  DEFAULT_RPC_URLS, GENERATOR_SCHEMA, defineFn, fetchJson, isAddress, lc, openChainReader, parseFlags, stableJson, writeOutputs,
} from "../../stablecoin_depeg_bot/targets/target_gen_common.mjs";
import { SKY_CHAINLOG, SOURCES } from "../../stablecoin_depeg_bot/targets/generate_depeg_targets.mjs";
import { SKY_CLIPPER_MAX_ROWS, SKY_LOCKSTAKE_CLIP_KEY, parseSkyClippers, skyClipperChainlogKey } from "../evm_live_signer.mjs";
import { SKY_DISCOVERY_MAX_CLIPPERS, SKY_SELECTORS } from "../sky_bark_redo.mjs";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
export const CLIPPERS_FILE = "sky_clippers.json";
export const PROVENANCE_FILE = "sky_clippers.provenance.json";
export const REGEN_COMMAND = "node keepers_evm/targets/generate_sky_targets.mjs";
export const DEFAULT_MIN_DEBT_DAI = 100_000n;
const RAY = 10n ** 27n;
const WAD = 10n ** 18n;

export const F = Object.freeze({
  getAddress: defineFn("getAddress(bytes32)", ["bytes32"], ["address"]),
  list: defineFn("list()", [], ["bytes32[]"]),
  version: defineFn("version()", [], ["string"]),
  dogIlks: defineFn("ilks(bytes32)", ["bytes32"], ["address", "uint256", "uint256", "uint256"]),
  dogHole: defineFn("Hole()", [], ["uint256"]),
  dogDirt: defineFn("Dirt()", [], ["uint256"]),
  vatIlks: defineFn("ilks(bytes32)", ["bytes32"], ["uint256", "uint256", "uint256", "uint256", "uint256"]),
  spotIlks: defineFn("ilks(bytes32)", ["bytes32"], ["address", "uint256"]),
  vat: defineFn("vat()", [], ["address"]),
  dog: defineFn("dog()", [], ["address"]),
  spotter: defineFn("spotter()", [], ["address"]),
  ilk: defineFn("ilk()", [], ["bytes32"]),
  stopped: defineFn("stopped()", [], ["uint256"]),
  tip: defineFn("tip()", [], ["uint192"]),
  chip: defineFn("chip()", [], ["uint64"]),
  chost: defineFn("chost()", [], ["uint256"]),
  tail: defineFn("tail()", [], ["uint256"]),
  cusp: defineFn("cusp()", [], ["uint256"]),
  count: defineFn("count()", [], ["uint256"]),
  clipList: defineFn("list()", [], ["uint256[]"]),
  sales: defineFn("sales(uint256)", ["uint256"], ["uint256", "uint256", "uint256", "address", "uint96", "uint256"]),
});

/** sales(uint256) answered as its raw ABI word count (the layout check; never decoded as a Sale). */
const RAW_SALES = Object.freeze({ sig: F.sales.sig, selector: F.sales.selector, data: (args) => F.sales.data(args), decode: (hex) => [(String(hex).length - 2) / 64] });

/** The keeper's own Sky selectors must be the ones verified here (a renamed getter would verify the wrong call). */
export function assertSelectorsMatchKeeper() {
  const pairs = [
    ["dogIlks", F.dogIlks], ["dogHole", F.dogHole], ["dogDirt", F.dogDirt], ["vatIlks", F.vatIlks], ["clipperIlk", F.ilk], ["clipperList", F.clipList],
    ["clipperCount", F.count], ["spotterIlks", F.spotIlks], ["clipperTip", F.tip], ["clipperChip", F.chip], ["clipperTail", F.tail], ["clipperCusp", F.cusp],
    ["clipperChost", F.chost], ["clipperSales", F.sales],
  ];
  for (const [k, fn] of pairs) {
    if (SKY_SELECTORS[k] !== fn.selector) throw new Error(`selector mismatch for ${k}: keeper ${SKY_SELECTORS[k]} vs ${fn.selector}`);
  }
  if (SKY_CLIPPER_MAX_ROWS !== SKY_DISCOVERY_MAX_CLIPPERS) throw new Error("SKY_CLIPPER_MAX_ROWS must equal SKY_DISCOVERY_MAX_CLIPPERS");
}

export const bytes32Ascii = (s) => `0x${Buffer.from(String(s), "ascii").toString("hex").padEnd(64, "0")}`;
export const asciiOfBytes32 = (h) => Buffer.from(String(h).slice(2), "hex").toString("ascii").replace(/\0+$/, "");
/** ChainLog keys that name an ilk's clipper (the CALC entries are price calculators, not clippers). */
export const isClipperKey = (k) => k === SKY_LOCKSTAKE_CLIP_KEY || (/^MCD_CLIP_[A-Z0-9_]+$/.test(k) && !k.startsWith("MCD_CLIP_CALC_"));

export async function generateSkyTargets({ rpcUrl = DEFAULT_RPC_URLS[1], minDebtDai = DEFAULT_MIN_DEBT_DAI, fetchImpl = globalThis.fetch, log = () => {} } = {}) {
  assertSelectorsMatchKeeper();
  const r = await openChainReader(1, rpcUrl, { fetchImpl });
  log(`chain 1: pinned block ${r.blockNumber} (${r.verifiedOn})`);
  const addresses = [];
  const add = (row) => addresses.push({ chainId: 1, blockNumber: r.blockNumber, verifiedOn: r.verifiedOn, ...row, address: lc(row.address) });
  const excluded = [];
  const exclude = (key, address, reason, extra = {}) => excluded.push({ chainId: 1, chainlogKey: key, address: lc(address), reason, ...extra });

  // ChainLog anchor (same checks as the depeg generator) + the API cross-check on every address used
  const api = await fetchJson(SOURCES.skyChainlogApi, { fetchImpl });
  const getKey = async (k) => lc((await r.call(SKY_CHAINLOG, F.getAddress, [bytes32Ascii(k)]))[0]);
  if ((await getKey("CHANGELOG")) !== SKY_CHAINLOG) throw new Error("Sky ChainLog: getAddress(CHANGELOG) is not the ChainLog itself");
  if (lc(api?.CHANGELOG) !== SKY_CHAINLOG) throw new Error("chainlog.sky.money names a different CHANGELOG");
  const version = (await r.call(SKY_CHAINLOG, F.version))[0];
  const keys = (await r.call(SKY_CHAINLOG, F.list))[0].map(asciiOfBytes32);
  add({ address: SKY_CHAINLOG, role: "sky-chainlog", source: `Sky ChainLog (${SOURCES.skyChainlogApi} CHANGELOG)`, checks: ["code", "getAddress(\"CHANGELOG\")=self", `version()=${version}`, `list() = ${keys.length} keys`] });
  const core = {};
  for (const [k, role, envVar] of [["MCD_DOG", "sky-dog", "KEEPER_SKY_DOG_ADDRESS"], ["MCD_VAT", "sky-vat", "KEEPER_SKY_VAT_ADDRESS"], ["MCD_SPOT", "sky-spotter", "KEEPER_SKY_SPOTTER_ADDRESS"]]) {
    const a = await getKey(k);
    if (!isAddress(a) || !(await r.code(a))) throw new Error(`ChainLog ${k} ${a} has no code`);
    if (lc(api?.[k]) !== a) throw new Error(`ChainLog ${k}: on-chain ${a} != chainlog.sky.money ${api?.[k]}`);
    core[k] = { address: a, role, envVar };
  }
  const [dog, vat, spot] = [core.MCD_DOG.address, core.MCD_VAT.address, core.MCD_SPOT.address];
  if (lc((await r.call(dog, F.vat))[0]) !== vat) throw new Error("Dog.vat() is not the ChainLog MCD_VAT");
  if (lc((await r.call(spot, F.vat))[0]) !== vat) throw new Error("Spotter.vat() is not the ChainLog MCD_VAT");
  const [hole, dirt] = [(await r.call(dog, F.dogHole))[0], (await r.call(dog, F.dogDirt))[0]];
  add({ ...core.MCD_DOG, source: `Sky ChainLog getAddress("MCD_DOG") at ${SKY_CHAINLOG}`, checks: ["code", "= chainlog.sky.money MCD_DOG", "vat()=MCD_VAT", `Hole()=${hole}`, `Dirt()=${dirt}`] });
  add({ ...core.MCD_VAT, source: `Sky ChainLog getAddress("MCD_VAT") at ${SKY_CHAINLOG}`, checks: ["code", "= chainlog.sky.money MCD_VAT"] });
  add({ ...core.MCD_SPOT, source: `Sky ChainLog getAddress("MCD_SPOT") at ${SKY_CHAINLOG}`, checks: ["code", "= chainlog.sky.money MCD_SPOT", "vat()=MCD_VAT"] });

  const candidates = [];
  for (const key of keys.filter(isClipperKey).sort()) {
    const clip = await getKey(key);
    if (!isAddress(clip) || !(await r.code(clip))) { exclude(key, clip, "no code"); continue; }
    if (lc(api?.[key]) !== clip) { exclude(key, clip, `chainlog.sky.money ${key} disagrees (${api?.[key] ?? "missing"})`); continue; }
    const reads = {};
    for (const k of ["ilk", "dog", "vat", "spotter", "stopped", "tip", "chip", "chost", "tail", "cusp", "count", "clipList"]) reads[k] = await r.tryCall(clip, F[k]);
    const unreadable = Object.entries(reads).filter(([, v]) => !v.ok).map(([k]) => k);
    if (unreadable.length) { exclude(key, clip, `${unreadable.join(", ")} unreadable`); continue; }
    const ilkHex = lc(reads.ilk.value[0]);
    const ilk = asciiOfBytes32(ilkHex);
    if (!/^[A-Z0-9][A-Z0-9-]{0,30}$/.test(ilk)) { exclude(key, clip, `ilk() ${ilkHex} is not a plain ASCII ilk name`); continue; }
    if (key !== SKY_LOCKSTAKE_CLIP_KEY && key !== skyClipperChainlogKey(ilk)) { exclude(key, clip, `ilk() ${ilk} does not belong to ChainLog key ${key}`, { ilk }); continue; }
    const ctx = { ilk };
    const dogIlk = await r.call(dog, F.dogIlks, [ilkHex]);
    if (lc(dogIlk[0]) !== clip) { exclude(key, clip, `Dog.ilks(${ilk}).clip is ${lc(dogIlk[0])}, not this clipper (replaced or offboarded)`, ctx); continue; }
    if (lc(reads.dog.value[0]) !== dog || lc(reads.vat.value[0]) !== vat || lc(reads.spotter.value[0]) !== spot) { exclude(key, clip, "dog() / vat() / spotter() are not the ChainLog MCD_DOG / MCD_VAT / MCD_SPOT", ctx); continue; }
    const stopped = reads.stopped.value[0];
    if (stopped >= 2n) { exclude(key, clip, `stopped()=${stopped}: redo (and new kicks) are disabled`, ctx); continue; }
    if (dogIlk[2] === 0n) { exclude(key, clip, "Dog.ilks(ilk).hole = 0: liquidations are off for this ilk", ctx); continue; }
    // the scanner's decodeClipperSale reads exactly 6 words: a different Sale layout would misread tic / top
    const sale = await r.tryCall(clip, RAW_SALES, [0n]);
    const saleWords = sale.ok ? sale.value[0] : null;
    if (saleWords !== 6) { exclude(key, clip, `sales(0) returned ${saleWords ?? "nothing"} ABI words, not the 6-word Sale the scanner's decodeClipperSale reads`, ctx); continue; }
    const v = await r.call(vat, F.vatIlks, [ilkHex]);
    const [Art, rate, spotRay, , dust] = v;
    const debtDai = (Art * rate) / (RAY * WAD);
    if (debtDai < minDebtDai) { exclude(key, clip, `ilk debt ${debtDai} DAI is below the ${minDebtDai} DAI floor`, ctx); continue; }
    candidates.push({ key, clip, ilk, ilkHex, debtDai, spotRay, dust, stopped, hole: dogIlk[2], dirt: dogIlk[3], chop: dogIlk[1], reads, active: reads.clipList.value[0].length, count: reads.count.value[0] });
  }
  candidates.sort((a, b) => (b.debtDai > a.debtDai ? 1 : b.debtDai < a.debtDai ? -1 : a.ilk < b.ilk ? -1 : 1));
  const kept = candidates.slice(0, SKY_CLIPPER_MAX_ROWS);
  for (const c of candidates.slice(SKY_CLIPPER_MAX_ROWS)) exclude(c.key, c.clip, `ranked below the ${SKY_CLIPPER_MAX_ROWS}-clipper cap by debt (${c.debtDai} DAI)`, { ilk: c.ilk });
  const rows = kept.map((c) => ({ ilk: c.ilk, clipper: c.clip, chainlogKey: c.key })).sort((a, b) => (a.ilk < b.ilk ? -1 : 1));
  parseSkyClippers(rows, { source: CLIPPERS_FILE }); // the keeper's own validator must accept what is written
  for (const c of kept) {
    add({
      address: c.clip, role: "sky-clipper", usedBy: [c.ilk], source: `Sky ChainLog getAddress("${c.key}") at ${SKY_CHAINLOG} (= chainlog.sky.money)`,
      grants: "armed, chain 1 only: Clipper.redo(uint256,address) with value 0 (no take, no bark)",
      checks: ["code", `ilk()=${c.ilk}`, `Dog.ilks(${c.ilk}).clip=self (chop ${c.chop}, hole ${c.hole}, dirt ${c.dirt})`, "dog()=MCD_DOG", "vat()=MCD_VAT", "spotter()=MCD_SPOT", `stopped()=${c.stopped}`,
        `tip()=${c.reads.tip.value[0]}`, `chip()=${c.reads.chip.value[0]}`, `chost()=${c.reads.chost.value[0]}`, `tail()=${c.reads.tail.value[0]}`, `cusp()=${c.reads.cusp.value[0]}`,
        `count()=${c.count} active auction(s), list() = ${c.active} id(s)`, "sales(0) = 6 words", `Vat.ilks(${c.ilk}) debt=${c.debtDai} DAI`],
    });
  }
  return { rows, addresses, excluded, core, chain: { chainName: "ethereum", blockNumber: r.blockNumber, verifiedOn: r.verifiedOn, chainlogVersion: version, clipperKeys: keys.filter(isClipperKey).length } };
}

export const OWNER_ASKS = Object.freeze([
  "Trade vs watch: the row schema has no watch-only flag. Disarmed, every row's auctions are discovered (Clipper.list()) and simulated only. Armed, the signer may call Clipper.redo(id, kpr) on every row's clipper (chain 1, value 0), gated as before by the scanner's SIMULATED_READY, KEEPER_SKY_MIN_PROFIT_USD, the gas caps and the breaker; remove a row to stop.",
  "Dog.bark targets (KEEPER_SKY_VAULTS_JSON) stay [] in env.example: urns are live state, and the keeper has no urn indexer yet. Listing urns to watch is the owner's call (or a follow-up indexer PR).",
  "Clipper.take (KEEPER_SKY_TAKES_JSON + KEEPER_SKY_TAKE_CALLEES) stays empty: a take needs an owner exchange callee contract with an on-chain minProfit; nothing here grants take.",
  "KEEPER_SKY_AUCTIONS_JSON stays []: auction ids are discovered every cycle on the rows' clippers.",
  "Debt floor 100,000 DAI per ilk and the 16-clipper cap (discovery's limit): --min-debt-dai changes the floor.",
]);

export function renderOutputs(result) {
  const provenance = {
    schema: GENERATOR_SCHEMA,
    bot: "keepers_evm",
    envVar: "KEEPER_SKY_CLIPPERS_FILE (or the same array in KEEPER_SKY_CLIPPERS_JSON); KEEPER_SKY_DOG_ADDRESS / KEEPER_SKY_VAT_ADDRESS / KEEPER_SKY_SPOTTER_ADDRESS",
    file: CLIPPERS_FILE,
    regenerate: REGEN_COMMAND,
    envValues: Object.fromEntries(Object.values(result.core).map((c) => [c.envVar, c.address])),
    counts: { rows: result.rows.length, addresses: result.addresses.length, excluded: result.excluded.length },
    chains: { 1: result.chain },
    addresses: result.addresses,
    excluded: result.excluded,
    ownerAsks: OWNER_ASKS,
  };
  return [
    { name: CLIPPERS_FILE, text: stableJson(result.rows) },
    { name: PROVENANCE_FILE, text: stableJson(provenance) },
  ];
}

export async function runCli(argv, { log = (s) => process.stdout.write(`${s}\n`), fetchImpl = globalThis.fetch } = {}) {
  const flags = parseFlags(argv, new Set(["rpc-1", "out", "min-debt-dai"]));
  if (flags.help) {
    log(`usage: ${REGEN_COMMAND} [--rpc-1 URL] [--min-debt-dai N] [--out DIR]  (read-only; defaults to a public key-free RPC)`);
    return 0;
  }
  const result = await generateSkyTargets({ rpcUrl: flags["rpc-1"] ?? DEFAULT_RPC_URLS[1], minDebtDai: BigInt(flags["min-debt-dai"] ?? DEFAULT_MIN_DEBT_DAI), fetchImpl, log });
  const written = writeOutputs(flags.out ? path.resolve(flags.out) : SCRIPT_DIR, renderOutputs(result));
  log(`${result.rows.length} clipper row(s), ${result.excluded.length} excluded; wrote ${written.length} file(s)`);
  return 0;
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href;
if (isMain) {
  runCli(process.argv.slice(2)).then((code) => {
    process.exitCode = code;
  }, (err) => {
    process.stderr.write(`generate_sky_targets: ${err?.message ?? err}\n`);
    process.exitCode = 1;
  });
}

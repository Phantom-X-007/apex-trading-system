/**
 * W69 Morpho targets (evm_hidden_edges_bot): the committed, generated MORPHO_TARGETS_FILE and MORPHO_BLUE.
 *   evm_hidden_edges_bot/targets/morpho_markets_1.json          MORPHO_TARGETS_FILE (market-only rows, chain 1)
 *   evm_hidden_edges_bot/targets/morpho_targets.provenance.json  every address: chain, role, source, block, date, checks
 *   evm_hidden_edges_bot/targets/morpho_owner_book.markets.json  owner-book morphoMarkets for scripts/generate_bot_routes.mjs
 * Offline: reads the committed files and runs them through the bot's own loader; no network.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

import { buildConfig } from "../../evm_hidden_edges_bot/hidden_edges_runner.mjs";
import { parseTargets } from "../../evm_hidden_edges_bot/morpho_preliq_watcher.mjs";
import { MORPHO_CHAINS, OWNER_BOOK_FILE, PROVENANCE_FILE, bareHex, decodeCreatePreLiquidation, morphoMarketId, CREATE_PRELIQ_TOPIC } from "../../evm_hidden_edges_bot/targets/generate_morpho_targets.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const DIR = path.join(ROOT, "evm_hidden_edges_bot", "targets");
const readJson = (f) => JSON.parse(fs.readFileSync(path.join(DIR, f), "utf8"));
const FILE = readJson("morpho_markets_1.json");
const PROV = readJson(PROVENANCE_FILE);
const BOOK = readJson(OWNER_BOOK_FILE);
const ENV = fs.readFileSync(path.join(ROOT, "evm_hidden_edges_bot", "env.example"), "utf8");
const envLine = (k) => (new RegExp(`^${k}=(.*)$`, "m").exec(ENV) ?? [])[1];
const lc = (s) => String(s).toLowerCase();

test("env.example points MORPHO_TARGETS_FILE at the committed file and MORPHO_BLUE at its verified Morpho", () => {
  assert.equal(envLine("MORPHO_TARGETS_FILE"), "evm_hidden_edges_bot/targets/morpho_markets_1.json");
  assert.equal(lc(envLine("MORPHO_BLUE")), FILE.morphoBlue);
  assert.equal(PROV.chains[1].morphoBlue, FILE.morphoBlue);
  assert.equal(PROV.chains[1].file, "morpho_markets_1.json");
});

test("the committed file loads through the bot's loader (parseTargets, bound to chain 1 / MORPHO_BLUE) as N market-only rows", () => {
  const rows = parseTargets(FILE, { chainId: 1, morpho: FILE.morphoBlue });
  assert.ok(rows.length >= 1, "at least one market");
  assert.equal(rows.length, PROV.chains[1].rows);
  assert.ok(rows.every((r) => r.marketOnly === true && r.borrower === undefined), "no borrower is listed: the indexer finds them");
  assert.throws(() => parseTargets(FILE, { chainId: 8453, morpho: FILE.morphoBlue }), /chainId 1 is not MORPHO_CHAIN_ID 8453/);
});

test("the start-up check accepts the env.example Morpho lines; the relative path is the repo root's, from any cwd", () => {
  const cwd = process.cwd();
  try {
    for (const dir of [ROOT, path.join(ROOT, "evm_hidden_edges_bot"), path.join(ROOT, "docs")]) {
      process.chdir(dir);
      const cfg = buildConfig({ MORPHO_BLUE: envLine("MORPHO_BLUE"), MORPHO_TARGETS_FILE: envLine("MORPHO_TARGETS_FILE"), FIREPIT_ENABLED: "0", EULER_ENABLED: "0" }, {});
      assert.equal(cfg.morpho.targetsFile, path.join(ROOT, "evm_hidden_edges_bot", "targets", "morpho_markets_1.json"));
    }
  } finally {
    process.chdir(cwd);
  }
});

test("every MORPHO_BLUE value in env.example's per-chain list is a verified provenance row of that chain", () => {
  for (const [chainId, c] of Object.entries(MORPHO_CHAINS)) {
    const row = PROV.addresses.find((a) => a.chainId === Number(chainId) && a.address === c.blue && a.role.startsWith("morpho-blue"));
    assert.ok(row, `chain ${chainId}: provenance row for ${c.blue}`);
    assert.ok(Number.isSafeInteger(row.blockNumber) && /^\d{4}-\d{2}-\d{2}$/.test(row.verifiedOn) && row.checks.includes("isIrmEnabled(adaptiveCurveIrm)=true"));
    assert.ok(new RegExp(c.blue.slice(2), "i").test(ENV), `env.example lists chain ${chainId}'s Morpho`);
  }
});

test("provenance: every address of every row is recorded (PreLiquidation, oracle, loan / collateral tokens) and the market id re-derives", () => {
  const irm = MORPHO_CHAINS[1].adaptiveCurveIrm;
  for (const r of FILE.targets) {
    const of = (role) => PROV.addresses.filter((a) => a.chainId === 1 && a.role === role && (a.marketId === bareHex(r.marketId) || (a.usedBy ?? []).includes(r.label)));
    const [pl] = of("morpho-preliquidation");
    assert.equal(pl?.address, r.preLiquidation, r.label);
    assert.ok(pl.checks.includes("factory.isPreLiquidation()=true") && pl.checks.includes("ID()=marketId"));
    assert.match(pl.checks.find((c) => c.startsWith("current opt-ins")), /=[1-9]\d*$/, "at least one borrower opted in");
    const [oracle] = of("morpho-market-oracle");
    assert.ok(oracle?.checks.includes("chainlinkOracleFactory.isMorphoChainlinkOracleV2()=true"), `${r.label}: verified oracle`);
    const [loan] = of("morpho-loan-token");
    const [coll] = of("morpho-collateral-token");
    assert.ok(loan && coll, r.label);
    const lltv = BigInt(/preLltv < lltv (\d+)/.exec(pl.checks.join(" "))[1]);
    assert.equal(lc(morphoMarketId([loan.address, coll.address, oracle.address, irm, lltv])), r.marketId, `${r.label}: keccak256(abi.encode(marketParams)) == marketId`);
    assert.deepEqual(BOOK.morphoMarkets[r.marketId], { chainId: 1, loanToken: loan.address, collateralToken: coll.address }, `${r.label}: owner book`);
  }
  assert.equal(PROV.counts.rows, FILE.targets.length);
  assert.ok(PROV.excluded.every((e) => e.chainId && e.address && e.reason), "every exclusion says why");
  assert.ok(PROV.ownerAsks.length >= 3);
});

test("generator helpers: CreatePreLiquidation decoding is strict", () => {
  const word = (v) => BigInt(v).toString(16).padStart(64, "0");
  const log = {
    topics: [CREATE_PRELIQ_TOPIC, `0x${word(0xa15)}`],
    data: `0x${"ab".repeat(32)}${word(8n * 10n ** 17n)}${word(1)}${word(2)}${word(3)}${word(4)}${word(0x0c1)}`,
    blockNumber: "0x10", transactionHash: `0x${"cd".repeat(32)}`,
  };
  const d = decodeCreatePreLiquidation(log);
  assert.equal(d.preLiquidation, `0x${"0".repeat(37)}a15`);
  assert.equal(d.marketId, `0x${"ab".repeat(32)}`);
  assert.deepEqual(d.params.slice(0, 5), [8n * 10n ** 17n, 1n, 2n, 3n, 4n]);
  assert.throws(() => decodeCreatePreLiquidation({ ...log, data: `${log.data}00` }), /malformed/);
  assert.throws(() => decodeCreatePreLiquidation({ ...log, topics: [`0x${"00".repeat(32)}`, log.topics[1]] }), /malformed/);
});

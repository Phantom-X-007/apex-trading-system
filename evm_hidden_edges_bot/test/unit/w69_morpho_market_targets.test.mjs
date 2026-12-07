// W69 Morpho targets: market-only MORPHO_TARGETS_FILE rows (no borrower; the bot's own Borrow-log discovery and durable
// index find the borrowers), the strict file reader (lstat, size cap), chain / Morpho binding, and the start-up check
// (exit 2 before any I/O). The per-borrower format keeps working. Mocked read-only RPC only: no network, no keys.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, before, describe, it } from "node:test";

import * as S from "../../rpc_and_safety.mjs";
import * as W from "../../morpho_preliq_watcher.mjs";
import * as R from "../../hidden_edges_runner.mjs";

const WAD = 10n ** 18n;
const E6 = 10n ** 6n;
const NOW = 1_795_737_600_000;
const HEAD = 21_000_000n;
const addr = (i) => `0x${BigInt(i).toString(16).padStart(40, "0")}`;
const word = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
const q = (n) => `0x${BigInt(n).toString(16)}`;
const MORPHO = addr(0xb10);
const MKT_A = `0x${"a1".repeat(32)}`;
const MKT_B = `0x${"b2".repeat(32)}`;
const PL_A = addr(0xa15);
const PL_OTHER = addr(0xa16);
const ORACLE = addr(0x0c1);
const IRM_ADDR = addr(0x1e1);
const LOAN = addr(0x05dc);
const COLL = addr(0xe7);
const PRICE = 3_000n * 10n ** 24n;
const LLTV = 860n * 10n ** 15n;
const PRE_LLTV = 800n * 10n ** 15n;
const HOT = addr(0x1001);
const COLD = addr(0x1003);
const POS = new Map([[HOT, [10n * WAD, 24_900n * E6]], [COLD, [10n * WAD, 15_000n * E6]]]);

const tmpDirs = [];
const tmpDir = () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "w69-morpho-"));
  tmpDirs.push(d);
  return d;
};
let realFetch;
let fetchCalls = 0;
before(() => {
  realFetch = globalThis.fetch;
  globalThis.fetch = async () => {
    fetchCalls += 1;
    throw new Error("network is forbidden in unit tests");
  };
});
after(() => {
  globalThis.fetch = realFetch;
  for (const d of tmpDirs) fs.rmSync(d, { recursive: true, force: true });
  assert.equal(fetchCalls, 0, "no test may reach the network");
});

/** Read-only in-memory Morpho chain (Multicall3 batches + Borrow eth_getLogs); records which PreLiquidation is asked. */
function mockChain({ events = [] } = {}) {
  const sel = Object.fromEntries(Object.entries(W.ABI).map(([k, f]) => [f.selector, k]));
  const chain = {
    methods: [],
    authAsked: [],
    async call(method, params = []) {
      chain.methods.push(method);
      S.assertReadOnlyMethod(method);
      if (method === "eth_chainId") return q(1n);
      if (method === "eth_blockNumber") return q(HEAD);
      if (method === "eth_getBlockByNumber") return { number: q(HEAD), timestamp: q(BigInt(NOW / 1000)), baseFeePerGas: "0x1" };
      if (method === "eth_gasPrice") return q(1_000_000_000n);
      if (method === "eth_getLogs") {
        const f = params[0];
        const from = BigInt(f.fromBlock);
        const to = BigInt(f.toBlock);
        return events
          .filter((e) => e.marketId === f.topics[1] && e.block >= from && e.block <= to)
          .map((e) => ({ address: MORPHO, topics: [f.topics[0], e.marketId, word(e.borrower), word(addr(9))], blockNumber: q(e.block), data: "0x" }));
      }
      if (method === "eth_call") {
        const [calls] = S.abiDecode(S.FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
        const rows = calls.map(([target, , cd]) => {
          const name = sel[cd.slice(0, 10)];
          const args = name ? S.abiDecode(W.ABI[name].inTypes, `0x${cd.slice(10)}`) : [];
          const out = (v) => [true, S.abiEncode(W.ABI[name].outTypes, v)];
          switch (name) {
            case "market": return out([10_000_000n * E6, 0n, 9_000_000n * E6, 9_000_000n * E6 * E6, BigInt(NOW / 1000), 0n]);
            case "idToMarketParams": return out([LOAN, COLL, ORACLE, IRM_ADDR, LLTV]);
            case "preLiquidationParams": return out([PRE_LLTV, 500n * 10n ** 15n, WAD, 1_010n * 10n ** 15n, 1_050n * 10n ** 15n, ORACLE]);
            case "position": {
              const [c, d] = POS.get(args[1]) ?? [0n, 0n];
              return out([0n, d * E6, c]);
            }
            case "isAuthorized":
              chain.authAsked.push(String(args[1]).toLowerCase());
              return out([true]);
            case "rateAtTarget": return out([(40n * 10n ** 15n) / W.SECONDS_PER_YEAR]);
            case "oraclePrice": return target === ORACLE ? out([PRICE]) : [false, "0x"];
            case "decimals": return out([6n]);
            default: return [false, "0x"];
          }
        });
        return S.abiEncode(S.FN_AGGREGATE3.outTypes, [rows]);
      }
      throw new Error(`unexpected ${method}`);
    },
  };
  return chain;
}
const cfgFor = (extra = {}) => W.morphoConfigFromEnv({ MORPHO_RPC_URLS: "https://x.test", MORPHO_BLUE: MORPHO, MORPHO_TARGETS_FILE: "targets.json", MORPHO_NATIVE_PRICE_USD: "3000", ...extra });
const marketRow = (marketId = MKT_A, preLiquidation = PL_A) => ({ marketId, preLiquidation, loanPriceUsd: "1" });
const EVENTS = [{ marketId: MKT_A, borrower: HOT, block: HEAD - 100n }, { marketId: MKT_A, borrower: COLD, block: HEAD - 50n }];

describe("parseTargets: market-only rows", () => {
  it("accepts market-only rows (marketOnly, no borrower) next to per-borrower rows, unchanged", () => {
    const rows = W.parseTargets({ chainId: 1, morphoBlue: MORPHO, targets: [marketRow(), { ...marketRow(MKT_B), label: "m-b" }, { marketId: MKT_A, borrower: HOT, preLiquidation: PL_A, loanPriceUsd: "1" }] }, { chainId: 1, morpho: MORPHO });
    assert.deepEqual(rows.map((r) => [r.marketId, r.marketOnly === true, r.borrower ?? null]), [[MKT_A, true, null], [MKT_B, true, null], [MKT_A, false, HOT]]);
    assert.equal(rows[0].loanPriceUsdWad, WAD);
    // the pre-W69 form (no chainId / morphoBlue, borrower rows only) still loads
    assert.equal(W.parseTargets({ targets: [{ marketId: MKT_A, borrower: HOT, preLiquidation: PL_A, loanPriceUsd: "1" }] })[0].borrower, HOT);
  });

  it("fails closed: unknown keys (a typo would turn a borrower row into a market row), zero addresses, duplicates, chain / Morpho mismatch", () => {
    const bad = {
      "typo borower": { targets: [{ ...marketRow(), borower: HOT }] },
      "unknown top-level key": { targets: [marketRow()], routes: {} },
      "array, not object": [marketRow()],
      "null row": { targets: [null] },
      "zero preLiquidation": { targets: [marketRow(MKT_A, addr(0))] },
      "zero borrower": { targets: [{ ...marketRow(), borrower: addr(0) }] },
      "two market-only rows for one market": { targets: [marketRow(), marketRow(MKT_A, PL_OTHER)] },
      "duplicate (marketId, borrower)": { targets: [{ ...marketRow(), borrower: HOT }, { ...marketRow(), borrower: HOT.toUpperCase().replace("0X", "0x") }] },
      "chainId as a string": { chainId: "1", targets: [marketRow()] },
      "file for chain 8453": { chainId: 8453, targets: [marketRow()] },
      "file for another Morpho": { morphoBlue: addr(0xb11), targets: [marketRow()] },
      "bad label": { targets: [{ ...marketRow(), label: "has spaces" }] },
      "no loanPriceUsd": { targets: [{ marketId: MKT_A, preLiquidation: PL_A }] },
      "empty targets": { targets: [] },
    };
    for (const [what, json] of Object.entries(bad)) {
      assert.throws(() => W.parseTargets(json, { chainId: 1, morpho: MORPHO }), (e) => e instanceof S.SafetyError && /INPUT_FILE_INVALID|INVALID_INPUT/.test(e.code), what);
    }
  });
});

describe("collectMorpho / scanMorpho with a market-only file", () => {
  it("the market-only row is a template: discovery finds the market's borrowers and they are scanned through its PreLiquidation", async () => {
    const chain = mockChain({ events: EVENTS });
    const out = await W.scanMorpho({ cfg: cfgFor(), rpc: chain, nowMs: NOW, readFile: () => ({ chainId: 1, morphoBlue: MORPHO, targets: [marketRow()] }), cycle: 1, morphoState: W.createMorphoScanState() });
    assert.equal(out.status, "OK", S.safeJson(out.summary));
    assert.equal(out.summary.templateMarkets, 1);
    assert.equal(out.summary.marketOnlyRows, 1);
    assert.equal(out.summary.evaluated, 2, "both discovered borrowers evaluated");
    assert.equal(out.summary.ready, 1, "the hot borrower is in the pre-liquidation window");
    assert.deepEqual([...new Set(chain.authAsked)], [PL_A], "isAuthorized(borrower, the row's PreLiquidation)");
    assert.ok(chain.methods.every((m) => S.READ_ONLY_METHODS.has(m)));
  });

  it("with no discovery and no index a market-only file scans nothing (OK, evaluated 0), never an error", async () => {
    const out = await W.scanMorpho({ cfg: cfgFor({ MORPHO_DISCOVERY_BLOCKS: "0" }), rpc: mockChain({ events: EVENTS }), nowMs: NOW, readFile: () => ({ targets: [marketRow()] }), cycle: 1, morphoState: W.createMorphoScanState() });
    assert.equal(out.status, "OK");
    assert.equal(out.summary.evaluated, 0);
    assert.equal(out.summary.templateMarkets, 1);
  });

  it("the durable index supplies the borrowers of a market-only row (discovery off)", async () => {
    const d = tmpDir();
    const cfg = cfgFor({ MORPHO_DISCOVERY_BLOCKS: "0", HIDDEN_EDGES_MORPHO_INDEX_PATH: path.join(d, "index.json"), HIDDEN_EDGES_MORPHO_INDEX_START_BLOCK: String(HEAD - 1_000n) });
    const out = await W.scanMorpho({ cfg, rpc: mockChain({ events: EVENTS }), nowMs: NOW, readFile: () => ({ targets: [marketRow()] }), cycle: 1, morphoState: W.createMorphoScanState() });
    assert.equal(out.status, "OK", S.safeJson(out.summary));
    assert.equal(out.summary.evaluated, 2);
    assert.equal(out.summary.morphoIndex.markets[MKT_A].borrowers, 2);
  });

  it("a market's market-only row is its template even when a per-borrower row with another PreLiquidation comes first", async () => {
    const chain = mockChain({ events: EVENTS });
    const targets = [{ marketId: MKT_A, borrower: addr(0x1009), preLiquidation: PL_OTHER, loanPriceUsd: "1" }, marketRow()];
    const out = await W.scanMorpho({ cfg: cfgFor(), rpc: chain, nowMs: NOW, readFile: () => ({ targets }), cycle: 1, morphoState: W.createMorphoScanState() });
    assert.equal(out.status, "OK");
    assert.equal(out.summary.evaluated, 2, "the listed borrower has no position (skipped); the two discovered ones are evaluated");
    const pairs = new Set(out.results.map((r) => r.borrower?.toLowerCase()));
    assert.ok(pairs.has(HOT) && pairs.has(COLD));
    assert.ok(chain.authAsked.includes(PL_A), "discovered borrowers use the market-only row's PreLiquidation");
  });
});

describe("strict file reader + start-up check", () => {
  it("readMorphoTargetsFile refuses a missing file, a directory, an oversized file and a symlink", () => {
    const d = tmpDir();
    const good = path.join(d, "t.json");
    fs.writeFileSync(good, JSON.stringify({ targets: [marketRow()] }));
    assert.equal(W.readMorphoTargetsFile("MORPHO_TARGETS_FILE", good).targets.length, 1);
    assert.throws(() => W.readMorphoTargetsFile("MORPHO_TARGETS_FILE", path.join(d, "missing.json")), /INPUT_FILE_MISSING|missing/i);
    assert.throws(() => W.readMorphoTargetsFile("MORPHO_TARGETS_FILE", d), (e) => e.code === "INPUT_FILE_INVALID");
    const big = path.join(d, "big.json");
    fs.writeFileSync(big, `{"targets":[]}${" ".repeat(W.MORPHO_TARGETS_FILE_MAX_BYTES)}`);
    assert.throws(() => W.readMorphoTargetsFile("MORPHO_TARGETS_FILE", big), (e) => e.code === "INPUT_FILE_INVALID");
    const link = path.join(d, "link.json");
    try {
      fs.symlinkSync(good, link);
    } catch {
      return; // no symlink privilege here (Windows without developer mode); POSIX CI covers it
    }
    assert.throws(() => W.readMorphoTargetsFile("MORPHO_TARGETS_FILE", link), /symlink/);
  });

  it("buildConfig validates the file once at start; main() exits 2 before any I/O on a bad file", async () => {
    const d = tmpDir();
    const write = (json) => {
      const p = path.join(d, `t-${Math.random().toString(16).slice(2)}.json`);
      fs.writeFileSync(p, typeof json === "string" ? json : JSON.stringify(json));
      return p;
    };
    const env = (file) => ({ HIDDEN_EDGES_STATE_DIR: d, MORPHO_RPC_URLS: "https://x.test", MORPHO_BLUE: MORPHO, MORPHO_NATIVE_PRICE_USD: "3000", FIREPIT_ENABLED: "0", EULER_ENABLED: "0", MORPHO_TARGETS_FILE: file });
    assert.equal(R.buildConfig(env(write({ chainId: 1, morphoBlue: MORPHO, targets: [marketRow()] })), {}).morpho.targetsFile.endsWith(".json"), true);
    for (const [what, file] of [
      ["missing", path.join(d, "nope.json")], ["not JSON", write("{")], ["typo key", write({ targets: [{ ...marketRow(), borower: HOT }] })],
      ["other chain", write({ chainId: 8453, targets: [marketRow()] })], ["other Morpho", write({ morphoBlue: addr(0xb11), targets: [marketRow()] })],
    ]) {
      assert.throws(() => R.buildConfig(env(file), {}), S.SafetyError, what);
      let io = 0;
      const lines = [];
      const code = await R.main(["--once"], { env: env(file), loadDotenv: false, rpcFactory: () => { io += 1; return null; }, stdout: { write: (s) => lines.push(s) } });
      assert.equal(code, 2, `${what}: ${lines.join("")}`);
      assert.equal(io, 0, `${what}: no RPC client was even created`);
    }
    // MORPHO disabled: the file is not read at all
    assert.doesNotThrow(() => R.buildConfig({ ...env(path.join(d, "nope.json")), MORPHO_ENABLED: "0" }, {}));
  });
});

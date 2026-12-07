/**
 * W69 Sky targets: KEEPER_SKY_CLIPPERS_FILE / KEEPER_SKY_CLIPPERS_JSON.
 *   - parseSkyClippers: one strict validator for the scan config and the call policy (fail closed, nothing skipped)
 *   - resolveKeeperTargetFiles: file -> JSON inlining; file + JSON, symlink, oversize, non-array refused (exit 2, no I/O)
 *   - call policy: each row grants exactly Clipper.redo on chain 1 (value 0); never take, never bark, never chain 8453
 *   - discovery: the rows are the configured clippers (labelled with their ilk) and their ilks are checked
 *   - armed start: verifySkyClippers proves every row from the pinned Sky ChainLog on every chain-1 read client; the
 *     tamper / injection repro (a fake clipper in the file) is refused at armed start with 0 broadcasts
 * Offline: in-memory chain + relays (live_harness), throwaway keys.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";
import { SKY_DISCOVERY_MAX_CLIPPERS } from "../../sky_bark_redo.mjs";
import {
  KEEPER_TARGET_FILE_MAX_BYTES, SKY_CHAINLOG_MAINNET, loadRunnerConfig, main, resolveKeeperTargetFiles, skyConfiguredClippers, verifySkyClippers,
} from "../../keeper_runner.mjs";
import { RPC_URL, RPC_URL_B, SIGNER_HEAD_BATCH, aggregate3WordsReturn, armedEnv, createMockEvm, tempDir, writeKeyFile } from "./live_harness.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const COMMITTED_FILE = path.join(HERE, "..", "..", "targets", "sky_clippers.json");
const REDO = S.POLICY_SELECTORS.clipperRedo;
const TAKE = S.POLICY_SELECTORS.clipperTake;
const BARK = S.POLICY_SELECTORS.dogBark;
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const DOG = A(0xd06);
const VAT = A(0x7a7);
const SPOT = A(0x5907);
const CLIP_ETH_A = A(0xc1a);
const CLIP_WBTC_A = A(0xc1b);
const FAKE = "0xdeadbeef00000000000000000000000000000c1d";
const ROW_ETH = { ilk: "ETH-A", clipper: CLIP_ETH_A, chainlogKey: "MCD_CLIP_ETH_A" };
const ROW_WBTC = { ilk: "WBTC-A", clipper: CLIP_WBTC_A, chainlogKey: "MCD_CLIP_WBTC_A" };
const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-sky-"));
let n = 0;
const writeRows = (rows) => {
  const p = path.join(dir, `clippers-${n++}.json`);
  fs.writeFileSync(p, typeof rows === "string" ? rows : JSON.stringify(rows));
  return p;
};
const policyOf = (env, chains = [1]) => S.buildEvmCallPolicy({ config: { prefix: "KEEPER", chains: new Map(chains.map((c) => [c, { chainId: c }])) }, env });
const ruleKeys = (policy) => [...policy.rules.keys()].sort();

// ---------------------------------------------------------------------------------------------------------------
// Mock Sky ChainLog / Dog / Clipper answers (selectors stated here, not imported from the code under test)
// ---------------------------------------------------------------------------------------------------------------
const SEL = Object.freeze({ getAddress: "0x21f8a721", dogIlks: "0xd9638d36", clipIlk: "0xc5ce281e", clipDog: "0xc3b3ad7f", clipVat: "0x36569e77" });
const wordAddr = (a) => `0x${String(a).toLowerCase().slice(2).padStart(64, "0")}`;
const ascii32 = (s) => Buffer.from(s, "ascii").toString("hex").padEnd(64, "0");
/** The mock chain's Sky: ChainLog keys, Dog.ilks(ilk).clip and each clipper's ilk / dog / vat. */
function skyChain({ chainlog = {}, dogClip = {}, clippers = {} } = {}) {
  const keys = { CHANGELOG: SKY_CHAINLOG_MAINNET, MCD_DOG: DOG, MCD_VAT: VAT, MCD_SPOT: SPOT, MCD_CLIP_ETH_A: CLIP_ETH_A, MCD_CLIP_WBTC_A: CLIP_WBTC_A, ...chainlog };
  const clipOf = { "ETH-A": CLIP_ETH_A, "WBTC-A": CLIP_WBTC_A, ...dogClip };
  const clips = { [CLIP_ETH_A]: { ilk: "ETH-A", dog: DOG, vat: VAT }, [CLIP_WBTC_A]: { ilk: "WBTC-A", dog: DOG, vat: VAT }, ...clippers };
  return ({ to, data }) => {
    const t = String(to).toLowerCase();
    const d = String(data).toLowerCase();
    const sel = d.slice(0, 10);
    if (t === SKY_CHAINLOG_MAINNET && sel === SEL.getAddress) {
      const name = Buffer.from(d.slice(10, 74), "hex").toString("ascii").replace(/\0+$/, "");
      return wordAddr(keys[name] ?? A(0));
    }
    if (t === DOG && sel === SEL.dogIlks) {
      const ilk = Buffer.from(d.slice(10, 74), "hex").toString("ascii").replace(/\0+$/, "");
      return `${wordAddr(clipOf[ilk] ?? A(0))}${"0".repeat(64 * 3)}`;
    }
    const c = clips[t];
    if (c && d === SEL.clipIlk) return `0x${ascii32(c.ilk)}`;
    if (c && d === SEL.clipDog) return wordAddr(c.dog);
    if (c && d === SEL.clipVat) return wordAddr(c.vat);
    return null;
  };
}
/** A chain-verified read client the way verifySkyClippers sees one (the signer head batch, then pinned eth_calls). */
function probeOf(answer, { head = 0x1400100n, log = [] } = {}) {
  return {
    provider: "mock",
    async call(method, params) {
      const [tx, tag] = params;
      if (String(tx.data).toLowerCase() === SIGNER_HEAD_BATCH) return aggregate3WordsReturn([1n, head, 0xabcdefn]);
      log.push({ to: String(tx.to).toLowerCase(), data: String(tx.data).toLowerCase(), tag });
      assert.equal(method, "eth_call");
      assert.equal(tag, `0x${head.toString(16)}`, "every proof read is pinned to the probe's head");
      const r = answer(tx);
      if (r === null) throw new Error("execution reverted");
      return r;
    },
  };
}

// ---------------------------------------------------------------------------------------------------------------
// parseSkyClippers
// ---------------------------------------------------------------------------------------------------------------
test("parseSkyClippers: valid rows (EIP-55 or one case) are normalised; blank and [] are empty", () => {
  assert.deepEqual(S.parseSkyClippers(""), []);
  assert.deepEqual(S.parseSkyClippers("[]"), []);
  const rows = S.parseSkyClippers(JSON.stringify([{ ...ROW_ETH, clipper: S.toChecksumAddress("0xc67963a226eddd77b91ad8c421630a1b0adff270") }, { ilk: "LSEV2-SKY-A", clipper: A(0xc1c), chainlogKey: "LOCKSTAKE_CLIP" }]));
  assert.deepEqual(rows, [{ ilk: "ETH-A", clipper: "0xc67963a226eddd77b91ad8c421630a1b0adff270", chainlogKey: "MCD_CLIP_ETH_A" }, { ilk: "LSEV2-SKY-A", clipper: A(0xc1c), chainlogKey: "LOCKSTAKE_CLIP" }]);
  assert.equal(S.SKY_CLIPPER_MAX_ROWS, SKY_DISCOVERY_MAX_CLIPPERS, "every allowed clipper is one discovery lists");
});

const MALFORMED = {
  "not JSON": "[{",
  "object, not array": JSON.stringify({ rows: [ROW_ETH] }),
  "null row": [null],
  "array row": [[ROW_ETH.ilk, ROW_ETH.clipper]],
  "missing chainlogKey": [{ ilk: "ETH-A", clipper: CLIP_ETH_A }],
  "unknown key (auctionId)": [{ ...ROW_ETH, auctionId: "1" }],
  "unknown key (maxValueWei)": [{ ...ROW_ETH, maxValueWei: "1" }],
  "lowercase ilk": [{ ...ROW_ETH, ilk: "eth-a" }],
  "ilk with spaces": [{ ...ROW_ETH, ilk: "ETH A" }],
  "ilk too long": [{ ...ROW_ETH, ilk: "A".repeat(32), chainlogKey: `MCD_CLIP_${"A".repeat(32)}` }],
  "non-address clipper": [{ ...ROW_ETH, clipper: "0xNOT" }],
  "zero clipper": [{ ...ROW_ETH, clipper: A(0) }],
  "bad EIP-55 checksum": [{ ...ROW_ETH, clipper: "0xC67963a226eddd77B91aD8c421630A1b0AdFF270" }],
  "chainlogKey of another ilk": [{ ...ROW_ETH, chainlogKey: "MCD_CLIP_ETH_B" }],
  "chainlogKey MCD_VAT": [{ ...ROW_ETH, chainlogKey: "MCD_VAT" }],
  "duplicate ilk": [ROW_ETH, { ...ROW_WBTC, ilk: "ETH-A", chainlogKey: "MCD_CLIP_ETH_A" }],
  "duplicate clipper (case)": [ROW_ETH, { ...ROW_WBTC, clipper: CLIP_ETH_A.toUpperCase().replace("0X", "0x") }],
  "17 rows": Array.from({ length: 17 }, (_, i) => ({ ilk: `X${i}-A`, clipper: A(0xc100 + i), chainlogKey: `MCD_CLIP_X${i}_A` })),
};
test("parseSkyClippers: every malformed row or table throws (scan config: CONFIG_INVALID, policy: CALL_POLICY_INVALID)", () => {
  for (const [what, rows] of Object.entries(MALFORMED)) {
    const raw = typeof rows === "string" ? rows : JSON.stringify(rows);
    assert.throws(() => S.parseSkyClippers(raw), (e) => e.code === "CONFIG_INVALID", what);
    assert.throws(() => policyOf({ KEEPER_SKY_CLIPPERS_JSON: raw }), (e) => e.code === "CALL_POLICY_INVALID", `policy: ${what}`);
    assert.throws(() => loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_SKY_CLIPPERS_JSON: raw }), /CONFIG_INVALID/, `config: ${what}`);
  }
});

// ---------------------------------------------------------------------------------------------------------------
// resolveKeeperTargetFiles (KEEPER_SKY_CLIPPERS_FILE)
// ---------------------------------------------------------------------------------------------------------------
test("KEEPER_SKY_CLIPPERS_FILE is inlined (normal form) and removed; the input env is not mutated; idempotent", () => {
  const file = writeRows([{ ...ROW_ETH, clipper: S.toChecksumAddress(CLIP_ETH_A) }]);
  const env = { KEEPER_SKY_CLIPPERS_FILE: file };
  const out = resolveKeeperTargetFiles(env);
  assert.equal(out.KEEPER_SKY_CLIPPERS_FILE, undefined);
  assert.deepEqual(JSON.parse(out.KEEPER_SKY_CLIPPERS_JSON), [ROW_ETH]);
  assert.equal(env.KEEPER_SKY_CLIPPERS_FILE, file, "input untouched");
  assert.deepEqual(resolveKeeperTargetFiles(out), out);
  // "[]" or blank next to a file is fine (the env.example default)
  assert.deepEqual(JSON.parse(resolveKeeperTargetFiles({ KEEPER_SKY_CLIPPERS_FILE: file, KEEPER_SKY_CLIPPERS_JSON: "[]" }).KEEPER_SKY_CLIPPERS_JSON), [ROW_ETH]);
});

test("KEEPER_SKY_CLIPPERS_FILE: file + non-empty JSON, missing, non-array, directory, oversize, symlink -> CONFIG_INVALID", () => {
  const file = writeRows([ROW_ETH]);
  assert.throws(() => resolveKeeperTargetFiles({ KEEPER_SKY_CLIPPERS_FILE: file, KEEPER_SKY_CLIPPERS_JSON: JSON.stringify([ROW_WBTC]) }), /CONFIG_INVALID.*both set/);
  assert.throws(() => resolveKeeperTargetFiles({ KEEPER_SKY_CLIPPERS_FILE: path.join(dir, "missing.json") }), /CONFIG_INVALID.*unreadable/);
  assert.throws(() => resolveKeeperTargetFiles({ KEEPER_SKY_CLIPPERS_FILE: writeRows({ rows: [] }) }), /CONFIG_INVALID.*JSON array/);
  assert.throws(() => resolveKeeperTargetFiles({ KEEPER_SKY_CLIPPERS_FILE: dir }), /CONFIG_INVALID.*regular file/);
  assert.throws(() => resolveKeeperTargetFiles({ KEEPER_SKY_CLIPPERS_FILE: writeRows(`[${" ".repeat(KEEPER_TARGET_FILE_MAX_BYTES)}]`) }), /CONFIG_INVALID.*over/);
  assert.throws(() => resolveKeeperTargetFiles({ KEEPER_SKY_CLIPPERS_FILE: writeRows([{ ...ROW_ETH, clipper: FAKE, extra: 1 }]) }), /CONFIG_INVALID.*unsupported key/);
  const link = path.join(dir, "link.json");
  try {
    fs.symlinkSync(file, link);
  } catch {
    return; // no symlink privilege on this host (Windows without developer mode): the lstat check is covered on POSIX CI
  }
  assert.throws(() => resolveKeeperTargetFiles({ KEEPER_SKY_CLIPPERS_FILE: link }), /CONFIG_INVALID.*symlink/);
});

test("main(): a bad clipper file exits 2 before any I/O, disarmed and armed", async () => {
  const deps = { ethRpc: { call: () => assert.fail("no I/O") }, stdout: { write: () => {} }, stderr: { write: () => {} } };
  const both = writeRows([ROW_ETH]);
  for (const env of [
    { KEEPER_SKY_CLIPPERS_FILE: both, KEEPER_SKY_CLIPPERS_JSON: JSON.stringify([ROW_WBTC]) },
    { KEEPER_SKY_CLIPPERS_FILE: writeRows([{ ilk: "ETH-A", clipper: FAKE }]) },
  ]) {
    assert.equal(await main(["--once"], { KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_ETH_RPC_URLS: "https://scan.invalid", ...env }, deps), 2);
  }
});

// ---------------------------------------------------------------------------------------------------------------
// Call policy: exactly what a row grants
// ---------------------------------------------------------------------------------------------------------------
test("call policy: each clipper row grants exactly Clipper.redo(uint256,address) on chain 1 with maxValueWei 0", () => {
  const base = ruleKeys(policyOf({}, [1, 8453]));
  const withRows = policyOf({ KEEPER_SKY_CLIPPERS_JSON: JSON.stringify([ROW_ETH, ROW_WBTC]) }, [1, 8453]);
  const added = ruleKeys(withRows).filter((k) => !base.includes(k));
  assert.deepEqual(added, [`1|${CLIP_ETH_A}|${REDO}`, `1|${CLIP_WBTC_A}|${REDO}`].sort());
  for (const k of added) assert.equal(withRows.rules.get(k), 0n, "value 0 only");
  assert.equal(added.some((k) => k.includes(TAKE) || k.includes(BARK)), false, "a row never grants take or bark");
  assert.equal(ruleKeys(policyOf({ KEEPER_SKY_CLIPPERS_JSON: JSON.stringify([ROW_ETH]) }, [8453])).some((k) => k.includes(CLIP_ETH_A)), false, "nothing on 8453");
  assert.equal(ruleKeys(policyOf({ KEEPER_ENABLE_SKY: "0", KEEPER_SKY_CLIPPERS_JSON: JSON.stringify([ROW_ETH]) })).some((k) => k.includes(CLIP_ETH_A)), false, "Sky off: no rule");
  assert.equal(withRows.ownerRows.size, 0, "no owner (value-bearing) rows");
});

test("discovery: the rows are the configured clippers, labelled with their ilk; their ilks join KEEPER_SKY_ILKS", () => {
  const env = { KEEPER_SKY_CLIPPERS_JSON: JSON.stringify([ROW_ETH, ROW_WBTC]), KEEPER_SKY_ILKS: "ETH-B" };
  assert.deepEqual([...skyConfiguredClippers(env)], [[CLIP_ETH_A, "ETH-A"], [CLIP_WBTC_A, "WBTC-A"]]);
  const cfg = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, ...env });
  assert.equal(cfg.sky.clippers.size, 2);
  assert.deepEqual(cfg.sky.discoveryIlks, ["ETH-B", "ETH-A", "WBTC-A"]);
  assert.equal(loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_ENABLE_SKY: "0", ...env }).sky.clippers.size, 0);
});

test("the committed sky_clippers.json loads through the keeper's loader (file -> config) as N clippers", () => {
  const rows = JSON.parse(fs.readFileSync(COMMITTED_FILE, "utf8"));
  assert.ok(rows.length >= 1 && rows.length <= S.SKY_CLIPPER_MAX_ROWS);
  const cfg = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_SKY_CLIPPERS_FILE: COMMITTED_FILE });
  assert.equal(cfg.sky.clippers.size, rows.length);
  for (const r of rows) assert.equal(cfg.sky.clippers.get(r.clipper), r.ilk);
});

// ---------------------------------------------------------------------------------------------------------------
// verifySkyClippers (unit)
// ---------------------------------------------------------------------------------------------------------------
test("verifySkyClippers: real rows verify on every read client; nothing to prove without rows", async () => {
  assert.deepEqual(await verifySkyClippers({ rows: [], probes: [] }), { verified: 0, clients: 0 });
  const out = await verifySkyClippers({ rows: [ROW_ETH, ROW_WBTC], probes: [probeOf(skyChain()), probeOf(skyChain(), { head: 0x1400101n })], env: { KEEPER_SKY_DOG_ADDRESS: S.toChecksumAddress(DOG), KEEPER_SKY_VAT_ADDRESS: VAT } });
  assert.deepEqual(out, { verified: 2, clients: 2 });
});

test("verifySkyClippers: each forged fact refuses with SKY_CLIPPER_NOT_VERIFIED", async () => {
  const fakeRow = { ilk: "ETH-A", clipper: FAKE, chainlogKey: "MCD_CLIP_ETH_A" };
  const cases = [
    ["fake clipper (not the ChainLog's)", [fakeRow], skyChain({ clippers: { [FAKE]: { ilk: "ETH-A", dog: DOG, vat: VAT } } }), {}, /ChainLog MCD_CLIP_ETH_A is not this clipper/],
    ["fake clipper that names itself in a forged ChainLog key but not in the Dog", [fakeRow], skyChain({ chainlog: { MCD_CLIP_ETH_A: FAKE }, clippers: { [FAKE]: { ilk: "ETH-A", dog: DOG, vat: VAT } } }), {}, /Dog\.ilks\(ilk\)\.clip is not this clipper/],
    ["clipper of another ilk", [{ ...ROW_ETH, clipper: CLIP_WBTC_A }], skyChain(), {}, /not this clipper/],
    ["clipper whose ilk() differs", [ROW_ETH], skyChain({ clippers: { [CLIP_ETH_A]: { ilk: "ETH-B", dog: DOG, vat: VAT } } }), {}, /Clipper\.ilk\(\) is not ETH-A/],
    ["clipper with another dog", [ROW_ETH], skyChain({ clippers: { [CLIP_ETH_A]: { ilk: "ETH-A", dog: A(0xbad), vat: VAT } } }), {}, /Clipper\.dog\(\) is not the ChainLog MCD_DOG/],
    ["clipper with another vat", [ROW_ETH], skyChain({ clippers: { [CLIP_ETH_A]: { ilk: "ETH-A", dog: DOG, vat: A(0xbad) } } }), {}, /Clipper\.vat\(\) is not the ChainLog MCD_VAT/],
    ["configured Dog is not the ChainLog's", [ROW_ETH], skyChain(), { KEEPER_SKY_DOG_ADDRESS: A(0xbad) }, /configured KEEPER_SKY_DOG_ADDRESS is not the ChainLog MCD_DOG/],
    ["configured Spotter is not the ChainLog's", [ROW_ETH], skyChain(), { KEEPER_SKY_SPOTTER_ADDRESS: A(0xbad) }, /KEEPER_SKY_SPOTTER_ADDRESS is not the ChainLog MCD_SPOT/],
    ["ChainLog CHANGELOG is not itself", [ROW_ETH], skyChain({ chainlog: { CHANGELOG: A(0xbad) } }), {}, /CHANGELOG/],
    ["clipper read reverts", [ROW_ETH], skyChain({ clippers: { [CLIP_ETH_A]: undefined } }), {}, /unreadable/],
  ];
  for (const [what, rows, answer, env, re] of cases) {
    await assert.rejects(verifySkyClippers({ rows, probes: [probeOf(answer)], env }), (e) => e.code === "SKY_CLIPPER_NOT_VERIFIED" && re.test(e.message), what);
  }
  await assert.rejects(verifySkyClippers({ rows: [ROW_ETH], probes: [] }), /SKY_CLIPPER_NOT_VERIFIED: no chain-1 read client/);
  // the ChainLog and the Dog vouch first: an unproven row's own address is never called
  const log = [];
  await assert.rejects(verifySkyClippers({ rows: [{ ilk: "ETH-A", clipper: FAKE, chainlogKey: "MCD_CLIP_ETH_A" }], probes: [probeOf(skyChain(), { log })] }), /SKY_CLIPPER_NOT_VERIFIED/);
  assert.equal(log.some((l) => l.to === FAKE), false, "no eth_call to the injected address");
  // every client must agree: a second provider whose Dog points elsewhere refuses
  await assert.rejects(verifySkyClippers({ rows: [ROW_ETH], probes: [probeOf(skyChain()), probeOf(skyChain({ dogClip: { "ETH-A": A(0xbad) } }))] }), /read client 1: /);
});

// ---------------------------------------------------------------------------------------------------------------
// Armed end to end (main --once): tamper / injection repro
// ---------------------------------------------------------------------------------------------------------------
const BLOCK_TS = 1_700_050_000n;
async function armedOnce({ rows, viaFile = true, chain = skyChain(), extra = {} }) {
  const d = tempDir("apex-w69-sky-armed-");
  const mock = createMockEvm({ headNumber: 0x1400100n, onCall: ({ to, data }) => {
    const r = chain({ to, data });
    return r === null ? null : { result: r };
  }, now: () => Number(BLOCK_TS) * 1000 });
  mock.state.headHash = `0x${"ab".repeat(32)}`;
  const stateDir = path.join(d, "state");
  const lockDir = path.join(d, "locks");
  const keyFile = writeKeyFile(d);
  const clippers = viaFile ? { KEEPER_SKY_CLIPPERS_FILE: writeRows(rows) } : { KEEPER_SKY_CLIPPERS_JSON: JSON.stringify(rows) };
  const env = armedEnv("KEEPER", { keyFile, extra: { KEEPER_STATE_DIR: stateDir, KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}`, KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_SKY_DOG_ADDRESS: DOG, KEEPER_SKY_VAT_ADDRESS: VAT, ...clippers, ...extra } });
  let err = "";
  try {
    const code = await main(["--once"], env, {
      ethRpc: { call: async () => { throw new Error("scan endpoint offline in this test"); } },
      now: () => Number(BLOCK_TS) * 1000, stdout: { write: () => {} }, stderr: { write: (s) => { err += s; } },
      live: { fetchImpl: mock.fetchImpl, lockDir, haltFiles: [path.join(d, "GLOBAL_HALT")] },
    });
    const events = fs.existsSync(path.join(stateDir, "events.jsonl")) ? fs.readFileSync(path.join(stateDir, "events.jsonl"), "utf8") : "";
    return { code, err, mock, relays: mock.state.relayLog.length, locked: fs.existsSync(S.signerLockPath(1, mock.signer.address, lockDir)), events };
  } finally {
    fs.rmSync(d, { recursive: true, force: true });
  }
}

test("tamper repro: a fake clipper injected into the clippers file is refused at armed start (SKY_CLIPPER_NOT_VERIFIED), 0 broadcasts, lock released", async () => {
  const fake = { ilk: "ETH-A", clipper: FAKE, chainlogKey: "MCD_CLIP_ETH_A" };
  for (const viaFile of [true, false]) {
    for (const rows of [[fake], [ROW_ETH, { ilk: "WBTC-A", clipper: FAKE, chainlogKey: "MCD_CLIP_WBTC_A" }]]) {
      const out = await armedOnce({ rows, viaFile });
      assert.equal(out.code, 2, out.err);
      assert.match(out.err, /LIVE_ARMED_REFUSED: .*SKY_CLIPPER_NOT_VERIFIED: .*is not this clipper/);
      assert.equal(out.relays, 0, "nothing signed or broadcast");
      assert.equal(out.locked, false, "the session closed and released the signer lock");
    }
  }
});

test("tamper repro: a fake clipper that answers ilk() / dog() / vat() like the real one is still refused (ChainLog + Dog are the root)", async () => {
  const chain = skyChain({ clippers: { [FAKE]: { ilk: "ETH-A", dog: DOG, vat: VAT } } });
  const out = await armedOnce({ rows: [{ ilk: "ETH-A", clipper: FAKE, chainlogKey: "MCD_CLIP_ETH_A" }], chain });
  assert.equal(out.code, 2, out.err);
  assert.match(out.err, /SKY_CLIPPER_NOT_VERIFIED/);
  assert.equal(out.relays, 0);
});

test("tamper repro: a tampered KEEPER_SKY_DOG_ADDRESS next to clipper rows is refused at armed start, 0 broadcasts", async () => {
  const out = await armedOnce({ rows: [ROW_ETH], extra: { KEEPER_SKY_DOG_ADDRESS: A(0xbad) } });
  assert.equal(out.code, 2, out.err);
  assert.match(out.err, /SKY_CLIPPER_NOT_VERIFIED: .*KEEPER_SKY_DOG_ADDRESS is not the ChainLog MCD_DOG/);
  assert.equal(out.relays, 0);
});

test("control: real clippers arm, the proof is logged (2 read clients), and nothing is broadcast without a ready plan", async () => {
  const out = await armedOnce({ rows: [ROW_ETH, ROW_WBTC] });
  assert.doesNotMatch(out.err, /SKY_CLIPPER_NOT_VERIFIED|LIVE_ARMED_REFUSED/, out.err);
  const proof = out.events.split("\n").filter(Boolean).map((l) => JSON.parse(l)).find((e) => e.event === "SKY_CLIPPERS_VERIFIED");
  assert.ok(proof, out.events.slice(0, 400));
  assert.equal(proof.rows, 2);
  assert.equal(proof.clients, 2);
  assert.equal(out.relays, 0, "the scan endpoint is offline: no plan, no broadcast");
});

/**
 * W69 (Lane B): realized profit from the V3 executor's ProfitSwept event (keepers_evm/realized_profit.mjs) and the
 * signer hook that records it when a transaction lands.
 *
 * Covered: the decoder against the exact ABI encoding (and against the sealed contract source), a log from the wrong
 * address, a reverted transaction, malformed logs, a duplicate settle, a failed write, a corrupt ledger, a restart in
 * the middle of settling (both crash orders), a late landing found through the nonce mark, and the status block.
 *
 * Offline: mock RPC, mock relays, throwaway keys, temp dirs. Nothing is sent anywhere.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

import * as S from "../../evm_live_signer.mjs";
import * as E from "../../executor_v3_encoder.mjs";
import * as R from "../../realized_profit.mjs";
import { createKeeperBreaker } from "../../evm_rpc.mjs";
import { keeperLiveSpec } from "../../keeper_live_plans.mjs";
import { loadRunnerConfig, openKeeperLive, runKeeperCycle } from "../../keeper_runner.mjs";
import { GWEI, armedEnv, createMockEvm, tempDir, writeKeyFile } from "./live_harness.mjs";
import { PROFIT_SWEPT_TOPIC0, addressTopic, mineSwept, pathWord, profitSweptLog } from "./realized_profit_fixture.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe9e9);
const OTHER = A(0xbad);
const TREASURY = "0x7777777777777777777777777777777777777777"; // the mock chain's treasury()
const USDC = A(0x52);
const WETH = E.WRAPPED_NATIVE_BY_CHAIN[1];
const HASH = `0x${"a1".repeat(32)}`;
const GAS = 210_000n * 12n * GWEI; // the mock's receipt: gasUsed x effectiveGasPrice
const ACTUAL = 15_000_000_000_000_000n; // 0.015 WETH: what the mock executor's trade makes

const sweptLog = (over = {}) => profitSweptLog({ executor: EXECUTOR, token: USDC, profit: 50_000_000n, treasury: TREASURY, txHash: HASH, ...over });
const receipt = (over = {}) => ({
  transactionHash: HASH, blockNumber: "0x1312d01", status: "0x1", to: EXECUTOR, gasUsed: S.toQuantity(210_000n), effectiveGasPrice: S.toQuantity(12n * GWEI),
  logs: [sweptLog()], ...over,
});
const decode = (rc, over = {}) => R.decodeProfitSweeps(rc, { hash: HASH, executor: EXECUTOR, topic0: PROFIT_SWEPT_TOPIC0, ...over });
const ledgerAt = (file, over = {}) => R.createRealizedProfitLedger(file, { chainId: 1, executor: EXECUTOR, topic0: PROFIT_SWEPT_TOPIC0, ...over });

async function withDir(fn) {
  const dir = tempDir("apex-w69-realized-");
  try {
    await fn(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

// ---------------------------------------------------------------------------------------------------------------
// The event and its decoder
// ---------------------------------------------------------------------------------------------------------------
test("ProfitSwept: the signature matches the sealed contract source and topic0 is its keccak256", () => {
  const src = fs.readFileSync(path.join(ROOT, "contracts", "ApexAtomicFlashExecutorV3.sol"), "utf8");
  const m = /event ProfitSwept\(([^)]*)\);/.exec(src);
  assert.ok(m, "the executor declares ProfitSwept");
  const params = m[1].split(",").map((p) => p.trim().split(/\s+/));
  assert.equal(`ProfitSwept(${params.map((p) => p[0]).join(",")})`, R.PROFIT_SWEPT_SIGNATURE);
  assert.deepEqual(params.map((p) => p.includes("indexed")), [true, true, false, true], "path, token and treasury are topics; profit is the data word");
  assert.deepEqual(params.map((p) => p.at(-1)), ["path", "token", "profit", "treasury"]);
  // known answer, produced outside this repo (pycryptodome keccak-256 and eth_hash agree)
  assert.equal(PROFIT_SWEPT_TOPIC0, "0xe8a80a60fe5576197dc45e8b62b6fa559fabf4529b4c9683107786fd8aa55242");
  assert.match(src, /address public constant NATIVE = 0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE;/);
  assert.equal(R.NATIVE_TOKEN, "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee");
});

test("decoder: the exact ABI encoding of one ProfitSwept from the executor", async () => {
  const log = sweptLog();
  // spelled out by hand: 3 indexed topics after topic0, one 32-byte data word
  assert.deepEqual(log.topics, [
    PROFIT_SWEPT_TOPIC0,
    `0x${Buffer.from("BATCH_STEPS").toString("hex")}${"00".repeat(21)}`,
    `0x${"00".repeat(12)}${USDC.slice(2)}`,
    `0x${"00".repeat(12)}${TREASURY.slice(2)}`,
  ]);
  assert.equal(log.data, `0x${(50_000_000n).toString(16).padStart(64, "0")}`);
  assert.deepEqual(decode(receipt()), { sweeps: [{ path: pathWord("BATCH_STEPS"), token: USDC, profit: "50000000", treasury: TREASURY }] });
  // a uint256 at the top of its range survives exactly (no float anywhere)
  const max = (1n << 256n) - 1n;
  assert.equal(decode(receipt({ logs: [sweptLog({ profit: max })] })).sweeps[0].profit, max.toString());
  // upper-case hex from a provider decodes the same
  const upper = { ...log, address: `0x${EXECUTOR.slice(2).toUpperCase()}`, topics: log.topics.map((t) => `0x${t.slice(2).toUpperCase()}`), data: `0x${log.data.slice(2).toUpperCase()}` };
  assert.deepEqual(decode(receipt({ logs: [upper] })), decode(receipt()));
  // every other executor event, and every event of any other contract, is passed over
  const paused = { address: EXECUTOR, topics: [S.keccak256Hex(S.utf8Bytes("PausedSet(bool,address)")), addressTopic(OTHER)], data: `0x${"0".repeat(63)}1` };
  const transfer = { address: USDC, topics: [S.keccak256Hex(S.utf8Bytes("Transfer(address,address,uint256)")), addressTopic(EXECUTOR), addressTopic(TREASURY)], data: log.data };
  assert.deepEqual(decode(receipt({ logs: [transfer, paused, log] })), decode(receipt()));

  // when ethers is installed (CI runs `npm ci` in mev_bot), the hand encoding must equal ethers' own
  const candidates = [process.env.APEX_ETHERS_MODULE, path.join(ROOT, "mev_bot", "node_modules", "ethers", "lib.esm", "index.js")].filter(Boolean);
  const found = candidates.find((c) => fs.existsSync(c));
  if (found) {
    const { ethers } = await import(pathToFileURL(found).href);
    const iface = new ethers.Interface([`event ${/event (ProfitSwept\([^)]*\));/.exec(fs.readFileSync(path.join(ROOT, "contracts", "ApexAtomicFlashExecutorV3.sol"), "utf8"))[1]}`]);
    const enc = iface.encodeEventLog("ProfitSwept", [ethers.encodeBytes32String("BATCH_STEPS"), USDC, 50_000_000n, TREASURY]);
    assert.deepEqual({ topics: enc.topics.map((t) => t.toLowerCase()), data: enc.data.toLowerCase() }, { topics: log.topics, data: log.data });
  }
});

test("decoder: a ProfitSwept from any other address is ignored, alone or beside the executor's own", () => {
  const forged = sweptLog({ executor: OTHER, profit: 999_000_000n });
  assert.deepEqual(decode(receipt({ logs: [forged] })), { reason: "NO_SWEEP" }, "the wrong emitter alone records nothing");
  assert.deepEqual(decode(receipt({ logs: [forged, sweptLog()] })).sweeps.map((s) => s.profit), ["50000000"], "only the executor's log counts");
  // the executor of ANOTHER session is the wrong address too
  assert.deepEqual(decode(receipt(), { executor: OTHER }), { reason: "NOT_EXECUTOR_TX" });
  assert.deepEqual(decode(receipt({ to: null }), { executor: OTHER }), { reason: "NO_SWEEP" });
});

test("decoder: missing, mismatched, reverted and log-less receipts record nothing", () => {
  assert.deepEqual(decode(null), { reason: "NO_RECEIPT" });
  assert.deepEqual(decode(undefined), { reason: "NO_RECEIPT" });
  assert.deepEqual(decode(receipt({ transactionHash: `0x${"b2".repeat(32)}` })), { reason: "NO_RECEIPT" }, "a receipt for another hash");
  assert.deepEqual(decode(receipt({ status: "0x0" })), { reason: "REVERTED" }, "a revert, even if a provider attached logs");
  assert.deepEqual(decode(receipt({ status: undefined })), { reason: "RECEIPT_INVALID" });
  assert.deepEqual(decode(receipt({ blockNumber: null })), { reason: "RECEIPT_INVALID" }, "not mined");
  assert.deepEqual(decode(receipt({ logs: undefined })), { reason: "NO_LOGS" });
  assert.deepEqual(decode(receipt({ logs: [] })), { reason: "NO_SWEEP" });
  assert.deepEqual(decode(receipt({ to: OTHER })), { reason: "NOT_EXECUTOR_TX" });
});

test("decoder: one malformed executor log refuses the whole receipt", () => {
  const good = sweptLog();
  const withTopics = (topics) => ({ ...good, topics });
  const bad = {
    "three topics (treasury missing)": withTopics(good.topics.slice(0, 3)),
    "five topics": withTopics([...good.topics, addressTopic(OTHER)]),
    "token topic with dirty high bytes": withTopics([good.topics[0], good.topics[1], `0x01${good.topics[2].slice(4)}`, good.topics[3]]),
    "treasury topic with dirty high bytes": withTopics([good.topics[0], good.topics[1], good.topics[2], `0xff${good.topics[3].slice(4)}`]),
    "short topic": withTopics([good.topics[0], good.topics[1].slice(0, 60), good.topics[2], good.topics[3]]),
    "empty data": { ...good, data: "0x" },
    "31-byte data": { ...good, data: good.data.slice(0, 64) },
    "two data words": { ...good, data: `${good.data}${"0".repeat(64)}` },
    "non-hex data": { ...good, data: `0x${"zz".repeat(32)}` },
    "zero profit (the contract refuses minProfit 0)": sweptLog({ profit: 0n }),
    "removed by a reorg": { ...good, removed: true },
    "a log of another transaction": { ...good, transactionHash: `0x${"c3".repeat(32)}` },
    "no topics array": { address: EXECUTOR, data: good.data },
    "no address": { topics: good.topics, data: good.data },
    "not an object": "0xdeadbeef",
    "null": null,
  };
  for (const [what, log] of Object.entries(bad)) {
    assert.deepEqual(decode(receipt({ logs: [log] })), { reason: "MALFORMED_LOG" }, what);
    assert.deepEqual(decode(receipt({ logs: [good, log] })), { reason: "MALFORMED_LOG" }, `${what}, beside a good log`);
  }
});

// ---------------------------------------------------------------------------------------------------------------
// The ledger
// ---------------------------------------------------------------------------------------------------------------
test("ledger: records once per hash, survives a restart, and never writes for a skip", async () => {
  await withDir(async (dir) => {
    const file = path.join(dir, "state", "realized.json");
    const ledger = ledgerAt(file);
    for (const [rc, reason] of [[null, "NO_RECEIPT"], [receipt({ status: "0x0" }), "REVERTED"], [receipt({ logs: [sweptLog({ executor: OTHER })] }), "NO_SWEEP"], [receipt({ logs: [{ ...sweptLog(), data: "0x" }] }), "MALFORMED_LOG"]]) {
      const out = ledger.record({ hash: HASH, receipt: rc, gasPaidWei: GAS });
      assert.deepEqual([out.ok, out.recorded, out.reason], [true, false, reason]);
    }
    assert.equal(fs.existsSync(path.dirname(file)), false, "a skip touches no disk");
    assert.equal(ledger.status().sweptTxs, 0);

    const first = ledger.record({ hash: HASH, receipt: receipt(), gasPaidWei: GAS });
    assert.deepEqual([first.ok, first.recorded], [true, true]);
    assert.deepEqual(first.entry, { hash: HASH, blockNumber: "20000001", gasPaidWei: GAS.toString(), sweeps: [{ path: pathWord("BATCH_STEPS"), token: USDC, profit: "50000000", treasury: TREASURY }] });
    const bytes = fs.readFileSync(file, "utf8");
    assert.deepEqual(fs.readdirSync(path.dirname(file)), ["realized.json"], "no temp file left behind");

    // the duplicate settle: the same receipt again, and again under an upper-case hash
    for (const h of [HASH, `0x${HASH.slice(2).toUpperCase()}`]) {
      const dup = ledger.record({ hash: h, receipt: receipt(), gasPaidWei: GAS });
      assert.deepEqual([dup.ok, dup.recorded, dup.reason, dup.anomaly], [true, false, "DUPLICATE", false]);
    }
    assert.equal(fs.readFileSync(file, "utf8"), bytes, "a duplicate rewrites nothing");

    // a second transaction in another token, then a restart: totals and the duplicate check both come back from disk
    const HASH2 = `0x${"d4".repeat(32)}`;
    const rc2 = receipt({ transactionHash: HASH2, blockNumber: "0x1312d02", logs: [sweptLog({ token: WETH, profit: ACTUAL, txHash: HASH2 })] });
    assert.equal(ledger.record({ hash: HASH2, receipt: rc2, gasPaidWei: GAS + 7n }).recorded, true);
    const reopened = ledgerAt(file);
    assert.equal(reopened.record({ hash: HASH, receipt: receipt(), gasPaidWei: GAS }).reason, "DUPLICATE");
    assert.equal(reopened.record({ hash: HASH2, receipt: rc2, gasPaidWei: GAS + 7n }).reason, "DUPLICATE");
    const st = reopened.status({ isNativeToken: E.isWrappedNativeToken });
    assert.deepEqual(st, {
      sweptTxs: 2, sweptByToken: { [USDC]: "50000000", [WETH]: ACTUAL.toString() }, gasPaidWei: (2n * GAS + 7n).toString(),
      nativeSweptWei: ACTUAL.toString(), netNativeWei: (ACTUAL - 2n * GAS - 7n).toString(),
      lastHash: HASH2, lastBlockNumber: "20000002", skippedThisSession: { DUPLICATE: 2 }, problem: null,
    });
    // without the wrapped-native predicate WETH stays in its own units: the native leg is then gas only (negative)
    assert.equal(reopened.status().nativeSweptWei, "0");
    assert.equal(reopened.status().netNativeWei, (-(2n * GAS + 7n)).toString());
    assert.equal(reopened.status({ isNativeToken: () => { throw new Error("boom"); } }).nativeSweptWei, "0", "a throwing predicate never breaks the status");
    // the executor's NATIVE sentinel is always 1:1 with wei
    const HASH3 = `0x${"e5".repeat(32)}`;
    reopened.record({ hash: HASH3, receipt: receipt({ transactionHash: HASH3, logs: [sweptLog({ token: R.NATIVE_TOKEN, profit: 5n, txHash: HASH3 })] }), gasPaidWei: GAS });
    assert.equal(reopened.status().nativeSweptWei, "5");
  });
});

test("ledger: the gas leg must be what the receipt proves, else nothing is recorded", async () => {
  await withDir(async (dir) => {
    const ledger = ledgerAt(path.join(dir, "realized.json"));
    const cases = [
      [receipt({ effectiveGasPrice: undefined }), GAS, "no effectiveGasPrice"],
      [receipt({ gasUsed: "210000" }), GAS, "gasUsed not a hex quantity"],
      [receipt(), GAS - 1n, "the signer's figure below gasUsed x effectiveGasPrice"],
      [receipt(), Number(GAS), "a float"],
      [receipt(), undefined, "missing"],
    ];
    for (const [rc, gasPaidWei, what] of cases) {
      const out = ledger.record({ hash: HASH, receipt: rc, gasPaidWei });
      assert.deepEqual([out.ok, out.recorded, out.reason, out.anomaly], [true, false, "GAS_UNKNOWN", true], what);
    }
    assert.equal(fs.existsSync(ledger.file), false);
    // a rollup fee on top of gas is fine: more than the product
    assert.equal(ledger.record({ hash: HASH, receipt: receipt(), gasPaidWei: GAS + 10n ** 12n }).recorded, true);
    assert.equal(ledger.status().gasPaidWei, (GAS + 10n ** 12n).toString());
  });
});

test("ledger: a failed write changes nothing and is retried; a corrupt file records nothing until it is moved aside", async () => {
  await withDir(async (dir) => {
    const file = path.join(dir, "realized.json");
    let failRename = true;
    const flaky = { ...fs, renameSync: (a, b) => { if (failRename) throw Object.assign(new Error("disk full"), { code: "ENOSPC" }); return fs.renameSync(a, b); } };
    const ledger = ledgerAt(file, { fsImpl: flaky });
    const failed = ledger.record({ hash: HASH, receipt: receipt(), gasPaidWei: GAS });
    assert.deepEqual([failed.ok, failed.recorded], [false, false]);
    assert.match(failed.reason, /^REALIZED_LEDGER_UNWRITABLE: realized\.json$/);
    assert.equal(fs.existsSync(file), false);
    assert.equal(ledger.status().sweptTxs, 0, "memory did not move ahead of the disk");
    failRename = false;
    assert.equal(ledger.record({ hash: HASH, receipt: receipt(), gasPaidWei: GAS }).recorded, true, "the retry records it, once");
    assert.equal(ledger.status().sweptTxs, 1);

    // a write that lands different bytes than were written (a torn / lying disk) is a failure too
    const HASH2 = `0x${"d4".repeat(32)}`;
    const rc2 = receipt({ transactionHash: HASH2, logs: [sweptLog({ txHash: HASH2 })] });
    const before = fs.readFileSync(file, "utf8");
    let lie = false;
    const lying = ledgerAt(file, { fsImpl: { ...fs, readFileSync: (f, enc) => (lie && f === file ? "{}" : fs.readFileSync(f, enc)) } });
    lie = true;
    assert.equal(lying.record({ hash: HASH2, receipt: rc2, gasPaidWei: GAS }).ok, false, "read-back mismatch");
    assert.equal(lying.status().sweptTxs, 1);
    // whatever did reach the disk, the retry and a restart both end with the entry counted once
    lie = false;
    assert.equal(lying.record({ hash: HASH2, receipt: rc2, gasPaidWei: GAS }).recorded, true);
    assert.equal(ledgerAt(file).status().sweptTxs, 2);
    assert.equal(ledgerAt(file).record({ hash: HASH2, receipt: rc2, gasPaidWei: GAS }).reason, "DUPLICATE");

    for (const [text, why] of [["{ torn", "not valid JSON"], ["{}", "no schema"], [before.replace('"chainId":1', '"chainId":8453'), "another chain's ledger"], [before.replace(/"gasPaidWei":"\d+"/, '"gasPaidWei":"1e18"'), "a non-integer total"]]) {
      fs.writeFileSync(file, text);
      const broken = ledgerAt(file);
      const out = broken.record({ hash: HASH2, receipt: rc2, gasPaidWei: GAS });
      assert.deepEqual([out.ok, out.recorded], [false, false], why);
      assert.match(out.reason, /^REALIZED_LEDGER_CORRUPT: realized\.json is not a valid ledger; move it aside/, why);
      assert.match(broken.status().problem, /^REALIZED_LEDGER_CORRUPT/, why);
      assert.equal(fs.readFileSync(file, "utf8"), text, "a corrupt ledger is never overwritten");
      // what has nothing to record still passes: an ordinary skip never needs the disk
      assert.equal(broken.record({ hash: HASH2, receipt: receipt({ transactionHash: HASH2, status: "0x0" }), gasPaidWei: GAS }).ok, true);
    }
  });
});

test("ledger: totals cover every entry ever recorded; only the last REALIZED_RECENT_MAX entries are kept", () => {
  // an in-memory disk: this test is about the window, not the fsync
  const files = new Map();
  const mem = {
    mkdirSync: () => {}, openSync: (f) => f, closeSync: () => {}, fsyncSync: () => {},
    writeSync: (f, text) => files.set(f, text), renameSync: (a, b) => { files.set(b, files.get(a)); files.delete(a); },
    readFileSync: (f) => { if (!files.has(f)) throw Object.assign(new Error("ENOENT"), { code: "ENOENT" }); return files.get(f); },
  };
  const ledger = ledgerAt("ledger.json", { fsImpl: mem });
  const n = R.REALIZED_RECENT_MAX + 3;
  const hashOf = (i) => `0x${i.toString(16).padStart(64, "0")}`;
  for (let i = 1; i <= n; i++) {
    const h = hashOf(i);
    assert.equal(ledger.record({ hash: h, receipt: receipt({ transactionHash: h, logs: [sweptLog({ profit: BigInt(i), txHash: h })] }), gasPaidWei: GAS }).recorded, true);
  }
  const doc = JSON.parse(files.get("ledger.json"));
  assert.equal(doc.schema, "apex.realized_profit.v1");
  assert.equal(doc.recent.length, R.REALIZED_RECENT_MAX);
  assert.equal(doc.recent[0].hash, hashOf(4), "the oldest three entries left the window");
  assert.equal(doc.sweptTxs, n);
  assert.equal(doc.sweptByToken[USDC], (BigInt(n) * BigInt(n + 1) / 2n).toString(), "the totals still hold every entry");
  assert.equal(doc.gasPaidWei, (BigInt(n) * GAS).toString());
  assert.throws(() => R.createRealizedProfitLedger("x.json", { chainId: 1, executor: EXECUTOR, topic0: "0x1234" }), TypeError);
  assert.throws(() => R.createRealizedProfitLedger("x.json", { chainId: 1, executor: "0x12", topic0: PROFIT_SWEPT_TOPIC0 }), TypeError);
});

// ---------------------------------------------------------------------------------------------------------------
// The signer hook: recorded when a transaction lands, before the pending record is settled
// ---------------------------------------------------------------------------------------------------------------
const STEPS = [
  { kind: "psmSellGem", psm: A(0x51), gem: A(0x52), outToken: A(0x53), usr: "$EXECUTOR", amountIn: "2000000" },
  { kind: "curveExchange", pool: A(0x61), i: 0, j: 1, tokenIn: A(0x53), tokenOut: A(0x52) },
];
const minProfitOf = (data) => E.abiDecode([`${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[2];
/** A mock mainnet whose executor's trade makes ACTUAL (the signer's probe sees InsufficientProfit(ACTUAL, max)). */
const chain = () => createMockEvm({
  executor: EXECUTOR,
  onCall: ({ to, data }) => {
    if (to !== EXECUTOR) return null;
    const mp = minProfitOf(data);
    return mp > ACTUAL ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [ACTUAL, mp]) } : { result: "0x" };
  },
});
const v3Plan = (id = "v3") => {
  const { binding } = E.bindV3Route({ chainId: 1, path: "BATCH_STEPS", profitToken: WETH, minProfit: "1000000000000000", steps: STEPS }, { executor: EXECUTOR, nativeUsdMicro: null });
  return { id, source: "test", chainId: 1, kind: "V3", to: EXECUTOR, data: binding.data, v3: binding, expectedProfitWei: null };
};
const recordingBreaker = () => {
  const log = [];
  return { log, check: () => ({ ok: true, reason: null }), recordRevert: (x) => log.push(["revert", x.outcome, x.hash]), recordSuccess: (x) => log.push(["success", x.hash]) };
};

async function open(dir, mock, { fsImpl, breaker, isNativeProfitToken = E.isWrappedNativeToken } = {}) {
  const keyFile = fs.existsSync(path.join(dir, "operator.key")) ? path.join(dir, "operator.key") : writeKeyFile(dir);
  const env = armedEnv("TESTBOT", { keyFile, executor: EXECUTOR });
  const spec = { botId: "testbot", prefix: "TESTBOT", armedKey: "TESTBOT_LIVE_ARMED", defaultChainIds: [1], requiresV3: () => true };
  const events = [];
  const session = await S.openEvmLiveSession({
    config: S.resolveLiveArming(env, spec).config, env, stateDir: path.join(dir, "state"),
    deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [], onEvent: (e) => events.push(e), isNativeProfitToken, ...(fsImpl ? { fsImpl } : {}), ...(breaker ? { breaker } : {}) },
  });
  return { session, events };
}
const ledgerFileOf = (dir, mock) => R.realizedProfitPath(path.join(dir, "state"), 1, mock.signer.address);
const realizedOf = (session) => session.statusFields().realizedProfit.chains["1"];
const ofType = (events, type) => events.filter((e) => e.type === type);

async function broadcast(session, id = "v3") {
  const r = await session.executeOne(v3Plan(id));
  assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
  return r;
}

test("signer: a landed sweep is recorded once, net of the gas it paid, and shown in the status beside the signer block", async () => {
  await withDir(async (dir) => {
    const mock = chain();
    const { session, events } = await open(dir, mock);
    try {
      const empty = session.statusFields();
      assert.equal(empty.realizedProfit.schema, "apex.realized_profit.v1");
      assert.deepEqual(empty.realizedProfit.chains["1"], {
        sweptTxs: 0, sweptByToken: {}, gasPaidWei: "0", nativeSweptWei: "0", netNativeWei: "0", lastHash: null, lastBlockNumber: null, skippedThisSession: {}, problem: null,
      });
      assert.equal(empty.liveSigner.armed, true, "the signer block is still there, unchanged");
      assert.equal(fs.existsSync(ledgerFileOf(dir, mock)), false, "reading the status writes nothing");

      const r = await broadcast(session);
      assert.equal(r.probe.actualProfit, ACTUAL.toString(), "the simulated figure the plan was gated on");
      assert.equal(realizedOf(session).sweptTxs, 0, "a broadcast realizes nothing");
      // it lands, sweeping a little less than the probe saw (the pool moved): the ledger takes the chain's number
      const swept = ACTUAL - 1_234n;
      const forged = profitSweptLog({ executor: OTHER, token: WETH, profit: 10n ** 30n, treasury: TREASURY, txHash: r.txHash });
      mineSwept(mock, r.txHash, { token: WETH, profit: swept, extraLogs: [forged] });
      assert.equal((await session.reconcile(1)).state, "MINED_SUCCESS");
      assert.equal(session.journal(1).record(), null);
      const st = realizedOf(session);
      assert.deepEqual(st, {
        sweptTxs: 1, sweptByToken: { [WETH]: swept.toString() }, gasPaidWei: GAS.toString(), nativeSweptWei: swept.toString(), netNativeWei: (swept - GAS).toString(),
        lastHash: r.txHash.toLowerCase(), lastBlockNumber: (mock.state.headNumber + 1n).toString(), skippedThisSession: {}, problem: null,
      });
      assert.deepEqual(ofType(events, "LIVE_REALIZED_PROFIT").map((e) => [e.hash, e.gasPaidWei, e.sweeps]), [[r.txHash.toLowerCase(), GAS.toString(), [{ token: WETH, profit: swept.toString() }]]]);
      // nothing more happens on later passes
      assert.equal((await session.reconcile(1)).state, "CLEAR");
      assert.deepEqual(realizedOf(session), st);
      const onDisk = JSON.parse(fs.readFileSync(ledgerFileOf(dir, mock), "utf8"));
      assert.equal(onDisk.recent[0].sweeps[0].treasury, TREASURY, "the ledger file keeps where it went");
      assert.ok(!JSON.stringify(session.statusFields()).includes(TREASURY.slice(2)), "the status does not");
    } finally {
      session.close();
    }
  });
});

test("signer: a reverted transaction and a sweep from the wrong address record nothing; the settle goes on", async () => {
  await withDir(async (dir) => {
    const mock = chain();
    const breaker = recordingBreaker();
    const { session, events } = await open(dir, mock, { breaker });
    try {
      const r1 = await broadcast(session, "reverts");
      mineSwept(mock, r1.txHash, { token: WETH, profit: ACTUAL, status: 0 });
      assert.equal((await session.reconcile(1)).state, "MINED_REVERTED");
      const r2 = await broadcast(session, "wrong-emitter");
      mineSwept(mock, r2.txHash, { logs: [profitSweptLog({ executor: OTHER, token: WETH, profit: ACTUAL, treasury: TREASURY, txHash: r2.txHash })] });
      assert.equal((await session.reconcile(1)).state, "MINED_SUCCESS", "the journal still settles");
      const r3 = await broadcast(session, "malformed");
      mineSwept(mock, r3.txHash, { logs: [{ ...profitSweptLog({ executor: EXECUTOR, token: WETH, profit: ACTUAL, treasury: TREASURY }), data: "0x" }] });
      assert.equal((await session.reconcile(1)).state, "MINED_SUCCESS");
      const st = realizedOf(session);
      assert.deepEqual([st.sweptTxs, st.sweptByToken, st.gasPaidWei, st.netNativeWei], [0, {}, "0", "0"]);
      assert.deepEqual(st.skippedThisSession, { REVERTED: 1, NO_SWEEP: 1, MALFORMED_LOG: 1 });
      assert.equal(fs.existsSync(ledgerFileOf(dir, mock)), false, "no ledger file was ever written");
      assert.deepEqual(ofType(events, "LIVE_REALIZED_PROFIT"), []);
      assert.deepEqual(ofType(events, "LIVE_REALIZED_PROFIT_UNREAD").map((e) => [e.hash, e.reason]), [[r2.txHash.toLowerCase(), "NO_SWEEP"], [r3.txHash.toLowerCase(), "MALFORMED_LOG"]]);
      assert.deepEqual(breaker.log.map((x) => x[0]), ["revert", "success", "success"], "the breaker's own accounting is untouched");
    } finally {
      session.close();
    }
  });
});

test("restart in the middle of settling: ledger written, crash before the pending record is removed -> counted once", async () => {
  await withDir(async (dir) => {
    const mock = chain();
    const breaker = recordingBreaker();
    const journalFile = S.pendingJournalPath(path.join(dir, "state"), 1, mock.signer.address);
    // the "crash": the pending record cannot be removed, so the settle stops right after the ledger write
    const stuck = { ...fs, rmSync: (f, o) => { if (f === journalFile) throw Object.assign(new Error("EBUSY"), { code: "EBUSY" }); return fs.rmSync(f, o); } };
    const first = await open(dir, mock, { fsImpl: stuck, breaker });
    let hash;
    try {
      hash = (await broadcast(first.session)).txHash.toLowerCase();
      mineSwept(mock, hash, { token: WETH, profit: ACTUAL });
      assert.equal((await first.session.reconcile(1)).state, "SETTLE_FAILED");
      assert.equal(first.session.journal(1).record().hash, hash, "the pending record is still on disk");
      assert.equal(realizedOf(first.session).sweptTxs, 1, "the ledger already holds the sweep");
      // retried in the same process: still once
      assert.equal((await first.session.reconcile(1)).state, "SETTLE_FAILED");
      assert.equal(realizedOf(first.session).sweptTxs, 1);
    } finally {
      first.session.close();
    }
    const bytes = fs.readFileSync(ledgerFileOf(dir, mock), "utf8");
    // the restart: a new session on the same state dir settles the record it finds at startup
    const second = await open(dir, mock, { breaker });
    try {
      assert.equal(second.session.journal(1).record(), null, "startup reconciliation settled it");
      const st = realizedOf(second.session);
      assert.deepEqual([st.sweptTxs, st.sweptByToken, st.gasPaidWei], [1, { [WETH]: ACTUAL.toString() }, GAS.toString()], "not counted twice");
      assert.deepEqual(st.skippedThisSession, { DUPLICATE: 1 });
      assert.equal(fs.readFileSync(ledgerFileOf(dir, mock), "utf8"), bytes, "the ledger file did not change");
      assert.deepEqual(ofType(second.events, "LIVE_REALIZED_PROFIT"), []);
      assert.deepEqual(breaker.log, [["success", hash]], "and the breaker saw it once across both sessions");
    } finally {
      second.session.close();
    }
  });
});

test("restart in the middle of settling: crash before the ledger write is durable -> the record stays, nothing is lost", async () => {
  await withDir(async (dir) => {
    const mock = chain();
    const breaker = recordingBreaker();
    const ledgerFile = ledgerFileOf(dir, mock);
    const noLedger = { ...fs, renameSync: (a, b) => { if (b === ledgerFile) throw Object.assign(new Error("ENOSPC"), { code: "ENOSPC" }); return fs.renameSync(a, b); } };
    const first = await open(dir, mock, { fsImpl: noLedger, breaker });
    let hash;
    try {
      hash = (await broadcast(first.session)).txHash.toLowerCase();
      const relayed = mock.state.relayLog.length;
      mineSwept(mock, hash, { token: WETH, profit: ACTUAL });
      const rec = await first.session.reconcile(1);
      assert.deepEqual([rec.state, rec.code], ["AMBIGUOUS", "REALIZED_PROFIT_UNWRITTEN"]);
      assert.equal(first.session.journal(1).record().hash, hash, "the pending record was NOT settled");
      assert.equal(fs.existsSync(ledgerFile), false);
      assert.equal(realizedOf(first.session).sweptTxs, 0);
      // fail closed: while the sweep cannot be recorded, nothing else is signed on this chain
      const blocked = await first.session.executeOne(v3Plan("next"));
      assert.equal(blocked.outcome, "BLOCKED_PENDING", JSON.stringify(blocked));
      assert.equal(mock.state.relayLog.length, relayed, "nothing more reached a relay");
    } finally {
      first.session.close();
    }
    const second = await open(dir, mock, { breaker });
    try {
      assert.equal(second.session.journal(1).record(), null);
      const st = realizedOf(second.session);
      assert.deepEqual([st.sweptTxs, st.sweptByToken, st.gasPaidWei, st.netNativeWei], [1, { [WETH]: ACTUAL.toString() }, GAS.toString(), (ACTUAL - GAS).toString()]);
      assert.equal(ofType(second.events, "LIVE_REALIZED_PROFIT").length, 1);
      assert.deepEqual(breaker.log, [["success", hash]], "the breaker was not charged again by the retries");
    } finally {
      second.session.close();
    }
  });
});

test("a corrupt ledger blocks the settle of a real sweep (never a silent loss) and never blocks an ordinary transaction", async () => {
  await withDir(async (dir) => {
    const mock = chain();
    const { session } = await open(dir, mock);
    try {
      const r1 = await broadcast(session, "one");
      fs.writeFileSync(ledgerFileOf(dir, mock), "{ torn");
      // a revert has nothing to record: it settles whatever the ledger's state
      mineSwept(mock, r1.txHash, { token: WETH, profit: ACTUAL, status: 0 });
      assert.equal((await session.reconcile(1)).state, "MINED_REVERTED");
      const r2 = await broadcast(session, "two");
      mineSwept(mock, r2.txHash, { token: WETH, profit: ACTUAL });
      const rec = await session.reconcile(1);
      assert.deepEqual([rec.state, rec.code], ["AMBIGUOUS", "REALIZED_PROFIT_UNWRITTEN"]);
      assert.match(realizedOf(session).problem, /^REALIZED_LEDGER_CORRUPT: realized_profit_1_0x[0-9a-f]{40}\.json is not a valid ledger; move it aside/);
      assert.equal(fs.readFileSync(ledgerFileOf(dir, mock), "utf8"), "{ torn", "the corrupt file is left for the operator");
    } finally {
      session.close();
    }
    // the operator moves it aside and restarts: the pending sweep is recorded
    fs.renameSync(ledgerFileOf(dir, mock), `${ledgerFileOf(dir, mock)}.corrupt`);
    const again = await open(dir, mock);
    try {
      assert.equal(again.session.journal(1).record(), null);
      assert.deepEqual([realizedOf(again.session).sweptTxs, realizedOf(again.session).problem], [1, null]);
    } finally {
      again.session.close();
    }
  });
});

test("late landing: a sweep that lands after its record expired is found through the nonce mark and recorded once", async () => {
  await withDir(async (dir) => {
    const mock = chain();
    const { session, events } = await open(dir, mock);
    try {
      const r = await broadcast(session, "first");
      mock.state.headNumber += 10n; // past maxBlockNumber + 1, no receipt anywhere
      assert.equal((await session.reconcile(1)).state, "EXPIRED_UNMINED");
      assert.equal(realizedOf(session).sweptTxs, 0);
      mineSwept(mock, r.txHash, { token: WETH, profit: ACTUAL, gasUsed: 200_000n, effectiveGasPrice: 11n * GWEI });
      const next = await broadcast(session, "second"); // the next send heals the mark from our own mined hash
      assert.equal(ofType(events, "LIVE_NONCE_MARK_HEALED").length, 1);
      const st = realizedOf(session);
      assert.deepEqual([st.sweptTxs, st.sweptByToken, st.gasPaidWei, st.lastHash], [1, { [WETH]: ACTUAL.toString() }, (200_000n * 11n * GWEI).toString(), r.txHash.toLowerCase()]);
      // the second transaction lands too: two entries, each once
      mineSwept(mock, next.txHash, { token: USDC, profit: 7_000_000n });
      assert.equal((await session.reconcile(1)).state, "MINED_SUCCESS");
      const both = realizedOf(session);
      assert.deepEqual([both.sweptTxs, both.sweptByToken], [2, { [WETH]: ACTUAL.toString(), [USDC]: "7000000" }]);
      assert.equal(both.netNativeWei, (ACTUAL - 200_000n * 11n * GWEI - GAS).toString(), "USDC stays in its own units; all gas comes off the native leg");
      assert.equal(ofType(events, "LIVE_REALIZED_PROFIT").length, 2);
    } finally {
      session.close();
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------
// keepers_evm status: realized beside simulated
// ---------------------------------------------------------------------------------------------------------------
test("keepers_evm status: the realized block (read back from an earlier session's ledger) sits beside the simulated soak totals", async () => {
  await withDir(async (dir) => {
    const mock = chain();
    const stateDir = path.join(dir, "state", "keepers_evm");
    // an earlier armed session landed one WETH sweep: its ledger is what a restart finds on disk
    const earlier = R.createRealizedProfitLedger(R.realizedProfitPath(stateDir, 1, mock.signer.address), { chainId: 1, executor: EXECUTOR, topic0: PROFIT_SWEPT_TOPIC0 });
    assert.equal(earlier.record({ hash: HASH, receipt: receipt({ logs: [sweptLog({ token: WETH, profit: ACTUAL })] }), gasPaidWei: GAS }).recorded, true);
    const keyFile = writeKeyFile(dir);
    const env = armedEnv("KEEPER", { keyFile, executor: EXECUTOR, extra: { KEEPER_STATE_DIR: stateDir, KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" } });
    const config = loadRunnerConfig({ ...env, KEEPER_LIVE_ARMED: "0" });
    const breaker = createKeeperBreaker({ statePath: config.breakerStatePath, haltPath: config.haltPath });
    const live = await openKeeperLive({ env, config, armedConfig: S.resolveLiveArming(env, keeperLiveSpec(env)).config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
    try {
      const status = await runKeeperCycle({ config, breaker, now: () => Date.now(), live });
      assert.equal(status.soakMetrics.schema, "apex.soak_metrics.v1");
      assert.match(status.soakMetrics.simulatedNetProfitUsdTotal, /^-?\d+\.\d{6}$/, "the simulated total is still reported");
      assert.equal(status.liveSigner.armed, true);
      assert.equal(status.realizedProfit.schema, "apex.realized_profit.v1");
      const realized = status.realizedProfit.chains["1"];
      assert.deepEqual([realized.sweptTxs, realized.sweptByToken, realized.gasPaidWei, realized.lastHash], [1, { [WETH]: ACTUAL.toString() }, GAS.toString(), HASH]);
      assert.equal(realized.netNativeWei, (ACTUAL - GAS).toString(), "the runner hands the signer the wrapped-native rule: WETH nets against gas");
      const onDisk = JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
      assert.deepEqual(onDisk.realizedProfit, status.realizedProfit, "the status file carries it");
      assert.equal(onDisk.soakMetrics.simulatedNetProfitUsdTotal, status.soakMetrics.simulatedNetProfitUsdTotal);
    } finally {
      live.close();
    }
  });
});

// Kit v2.6 (audit MEVBOT-1): the v2.5 keeper's durable pending-transaction journal and nonce mark. A crash between the
// broadcast and the receipt must not lose the gas charge or let a restarted keeper send blindly; a nonce this keeper did
// not journal must refuse every send. Mocked provider only: nothing leaves the process.
import { describe, test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { ethers } from "ethers";
import { executorArtifact } from "../helpers.mjs";
import {
  createKeeper, loadConfig, feePlan, createPendingJournal, createNonceMark, isMinedReceiptFor, PENDING_TX_SCHEMA,
} from "../../keeper_engine.mjs";
import { TOKENS } from "../../hyperevm_common.mjs";

const E18 = 10n ** 18n;
const gwei = (n) => ethers.parseUnits(String(n), "gwei");
const W = TOKENS.WHYPE.address;
const lc = (a) => String(a).toLowerCase();
const tmp = (tag) => fs.mkdtempSync(path.join(os.tmpdir(), `apex-v26-${tag}-`));
const rand = () => ethers.Wallet.createRandom().address;
const art = executorArtifact();
const XI = new ethers.Interface(art.abi);
const EXEC = rand();
const KEY = ethers.Wallet.createRandom().privateKey;
const gctx = (n = 16) => ({ blockNumber: n, baseFeeWei: gwei(0.1), blockGasLimit: 3_000_000n, fees: feePlan({ baseFeeWei: gwei(0.1), priorityWei: gwei(0.01), maxGasWei: gwei(2) }) });
const plan = () => ({
  label: "amt1", fn: "executeMorphoFlashArb", args: [rand(), W, E18, { minProfit: 1n, steps: [] }], profitToken: W,
  gasEstimated: true, fits: true, floorOk: true, netUsd: 40, profitUsd: 70, hypeUsd: 50, minProfit: 10n ** 16n,
  profitRaw: E18, gasLimit: 500_000n, bid: { ok: true, perGasWei: gwei(1) }, pricedAtBlock: 16,
});

/** The scan / re-simulation RPC: a fresh head (at the keeper's clock) at block 16 and a profitable simulation. */
const rpcAt = (clock = Date.now) => ({
  async call(method, params) {
    if (method === "eth_getBlockByNumber") return { number: "0x10", timestamp: ethers.toQuantity(Math.floor(clock() / 1000)), baseFeePerGas: ethers.toQuantity(gwei(0.1)), gasLimit: "0x2dc6c0" };
    if (method === "eth_call" && lc(params[0].to) === lc(EXEC)) throw Object.assign(new Error("execution reverted"), { data: XI.encodeErrorResult("InsufficientProfit", [E18, ethers.MaxUint256]) });
    throw new Error(`unexpected ${method}`);
  },
  async batch() { return []; },
});
const rpc = rpcAt();

/**
 * A mocked chain for one operator key: `nonce` is the mined (latest) nonce, `receipts` the mined receipts by hash (ethers
 * shape), `mempool` the hashes an endpoint knows. broadcast() records the signed transaction; mine() lands it.
 */
function chain({ nonce = 7 } = {}) {
  const c = { nonce, receipts: new Map(), mempool: new Set(), sent: [], wait: "receipt", receiptErr: null, journalSeenAtBroadcast: [] };
  c.mine = (tx, status = 1, gasUsed = 300_000n) => {
    c.receipts.set(lc(tx.hash), { hash: tx.hash, blockNumber: 17, gasUsed, gasPrice: gwei(1.1), status, logs: [] });
    c.nonce = Math.max(c.nonce, tx.nonce + 1);
  };
  c.provider = (dir) => ({
    getTransactionCount: async () => c.nonce,
    getBalance: async () => 10n * E18,
    broadcastTransaction: async (raw) => {
      const tx = ethers.Transaction.from(raw);
      const f = path.join(dir, "pending_tx.json");
      c.journalSeenAtBroadcast.push(fs.existsSync(f) ? JSON.parse(fs.readFileSync(f, "utf-8")) : null);
      c.sent.push(tx);
      c.mempool.add(lc(tx.hash));
    },
    getTransaction: async (h) => (c.mempool.has(lc(h)) || c.receipts.has(lc(h)) ? { hash: h } : null),
    getTransactionReceipt: async (h) => {
      if (c.receiptErr) throw c.receiptErr;
      return c.receipts.get(lc(h)) ?? null;
    },
    waitForTransaction: async (h) => {
      if (c.wait === "crash") return new Promise(() => {});           // the process dies here: never resolves
      if (c.wait === "timeout") return null;
      c.mine(c.sent.find((t) => lc(t.hash) === lc(h)));
      return c.receipts.get(lc(h));
    },
  });
  return c;
}

function keeper(c, { dir = tmp("k"), env = {}, now } = {}) {
  const config = loadConfig({ APEX_MAX_DAILY_GAS_HYPE: "5", APEX_MAX_DAILY_PRIORITY_SPEND_USD: "10000", APEX_MORPHO_SCAN: "0", ...env });
  const signer = new ethers.Wallet(KEY);
  const k = createKeeper({ rpc: rpcAt(now), config, artifact: art, signer, provider: c.provider(dir), mids: async () => ({ HYPE: 60 }), stateDir: dir, borrowerCachePath: path.join(dir, "b.json"), poolsList: [], ...(now ? { now } : {}) });
  k.state.exec = { address: EXEC, from: signer.address, overrides: null, virtual: false };
  k.state.armed = true;
  return { k, dir };
}
const settle = () => new Promise((r) => setImmediate(r));

describe("MEVBOT-1: the pending-tx journal is durable before the broadcast", () => {
  test("the signed hash and nonce are on disk when the endpoint receives the bytes, and gone once the receipt is charged", async () => {
    const c = chain();
    const { k, dir } = keeper(c);
    const r = await k.maybeExecute(plan(), gctx());
    assert.equal(r.status, "EXECUTED_PROFIT_CAPTURED");
    const seen = c.journalSeenAtBroadcast[0];
    assert.ok(seen, "pending_tx.json existed when broadcastTransaction ran");
    assert.equal(seen.schema, PENDING_TX_SCHEMA);
    assert.equal(seen.hash, lc(c.sent[0].hash));
    assert.equal(seen.nonce, 7);
    assert.equal(seen.gasLimit, "500000");
    assert.equal(fs.existsSync(path.join(dir, "pending_tx.json")), false, "settled after the charge");
    assert.deepEqual(JSON.parse(fs.readFileSync(path.join(dir, "nonce_mark.json"), "utf-8")).next, 8);
    assert.ok(k.state.breaker.chargedTx.includes(lc(c.sent[0].hash)), "charged once, by hash");
  });

  test("a crash after the broadcast: the restarted keeper charges the landed transaction and never resends it", async () => {
    const c = chain();
    c.wait = "crash";
    const dir = tmp("crash");
    const first = keeper(c, { dir });
    first.k.maybeExecute(plan(), gctx());                                   // dies waiting for the receipt
    for (let i = 0; i < 200 && c.sent.length === 0; i++) await settle();
    assert.equal(c.sent.length, 1);
    const tx1 = c.sent[0];
    assert.equal(first.k.state.breaker.dailyGasWei, 0n, "nothing charged before the crash");
    c.mine(tx1, 0);                                                         // it lands (a revert) while nobody watches
    c.wait = "receipt";
    const second = keeper(c, { dir });                                      // pm2 restart: same state dir
    const r = await second.k.maybeExecute(plan(), gctx());
    assert.equal(r.status, "EXECUTED_PROFIT_CAPTURED");
    assert.equal(c.sent.length, 2, "exactly one new send");
    assert.equal(c.sent[1].nonce, 8, "a fresh nonce, not a replay of the crashed one");
    assert.ok(second.k.state.breaker.chargedTx.includes(lc(tx1.hash)), "the crashed transaction is charged");
    assert.equal(second.k.state.breaker.dailyGasWei, 2n * 300_000n * gwei(1.1), "both transactions' gas is on the breaker");
  });

  test("a journalled transaction not yet mined refuses every send; a failed or malformed lookup keeps the record", async () => {
    const c = chain();
    c.wait = "timeout";
    const dir = tmp("pending");
    const a = keeper(c, { dir });
    assert.equal((await a.k.maybeExecute(plan(), gctx())).status, "TX_TIMEOUT");
    fs.rmSync(path.join(dir, "HALT"), { force: true });                     // even after the owner clears the HALT...
    const b = keeper(c, { dir });
    const r = await b.k.maybeExecute(plan(), gctx());
    assert.equal(r.status, "SKIP_PENDING_TX_UNRECONCILED");
    assert.match(r.reason, /not mined yet/);
    assert.equal(c.sent.length, 1, "...nothing is sent while the first one's fate is unknown");
    c.receiptErr = new Error("socket hang up");
    assert.match((await b.k.maybeExecute(plan(), gctx())).reason, /lookup failed/);
    c.receiptErr = null;
    c.receipts.set(lc(c.sent[0].hash), { hash: ethers.ZeroHash, blockNumber: 17, gasUsed: 1n, status: 1 });
    assert.match((await b.k.maybeExecute(plan(), gctx())).reason, /RECEIPT_MALFORMED/);
    assert.ok(fs.existsSync(path.join(dir, "pending_tx.json")), "the record is kept");
    assert.equal(c.sent.length, 1);
  });

  test("its nonce consumed without its receipt: charged at its worst case, then the next send halts as FOREIGN_NONCE", async () => {
    const c = chain();
    c.wait = "timeout";
    const dir = tmp("consumed");
    await keeper(c, { dir }).k.maybeExecute(plan(), gctx());
    fs.rmSync(path.join(dir, "HALT"), { force: true });
    c.nonce = 8;                                                            // nonce 7 used, but not by our hash
    const b = keeper(c, { dir });
    const r = await b.k.maybeExecute(plan(), gctx());
    assert.equal(b.k.state.pendingCheck.state, "NONCE_CONSUMED");
    assert.equal(b.k.state.breaker.dailyGasWei, 500_000n * BigInt(c.sent[0].maxFeePerGas), "worst case: gas limit x maxFeePerGas");
    assert.equal(r.status, "HALT_FOREIGN_NONCE");
    assert.ok(fs.existsSync(path.join(dir, "HALT")));
    assert.equal(c.sent.length, 1);
  });

  test("a nonce this keeper never journalled halts; a lagging endpoint only skips", async () => {
    const c = chain();
    const dir = tmp("foreign");
    const a = keeper(c, { dir });
    assert.equal((await a.k.maybeExecute(plan(), gctx())).status, "EXECUTED_PROFIT_CAPTURED");
    c.nonce = 7;                                                            // a lagging read node
    assert.equal((await a.k.maybeExecute(plan(), gctx())).status, "SKIP_NONCE_MARK");
    assert.equal(fs.existsSync(path.join(dir, "HALT")), false);
    c.nonce = 9;                                                            // someone else used the key
    const r = await a.k.maybeExecute(plan(), gctx());
    assert.equal(r.status, "HALT_FOREIGN_NONCE");
    assert.match(r.reason, /FOREIGN_NONCE/);
    assert.ok(fs.existsSync(path.join(dir, "HALT")));
    assert.equal(c.sent.length, 1);
  });

  test("a lost mark write after a mined send heals by the journalled hash (charged once), not a FOREIGN_NONCE", async () => {
    const c = chain();
    const dir = tmp("heal");
    const a = keeper(c, { dir });
    assert.equal((await a.k.maybeExecute(plan(), gctx())).status, "EXECUTED_PROFIT_CAPTURED");
    const h1 = lc(c.sent[0].hash);
    assert.ok(createNonceMark(path.join(dir, "nonce_mark.json")).write(7, h1), "the pre-send mark, as if the settle write was lost");
    const gasBefore = a.k.state.breaker.dailyGasWei;
    const r = await keeper(c, { dir }).k.maybeExecute(plan(), gctx());
    assert.equal(r.status, "EXECUTED_PROFIT_CAPTURED");
    assert.equal(c.sent[1].nonce, 8);
    assert.equal(fs.existsSync(path.join(dir, "HALT")), false);
    const b = keeper(c, { dir });
    assert.equal(b.k.state.breaker.dailyGasWei, gasBefore + 300_000n * gwei(1.1), "the healed hash is not charged twice");
  });

  test("a rejected send whose endpoint does not know it drops after APEX_TX_TIMEOUT_MS; its nonce is reused, never its bytes", async () => {
    const t = { v: Date.now() };
    const c = chain();
    const dir = tmp("drop");
    const prov = c.provider(dir);
    const base = prov.broadcastTransaction;
    c.provider = () => ({ ...prov, broadcastTransaction: async (raw) => { await base(raw); c.mempool.clear(); throw new Error("nonce too low"); } });
    const b = keeper(c, { dir, now: () => t.v });
    assert.equal((await b.k.maybeExecute(plan(), gctx())).status, "BROADCAST_ERROR");
    assert.equal((await b.k.maybeExecute(plan(), gctx())).status, "SKIP_PENDING_TX_UNRECONCILED", "kept until the timeout");
    t.v += 31_000;
    c.provider = () => prov;
    const d = keeper(c, { dir, now: () => t.v });
    const r = await d.k.maybeExecute(plan(), gctx());
    assert.equal(d.k.state.pendingCheck.state, "DROPPED_UNKNOWN");
    assert.equal(r.status, "EXECUTED_PROFIT_CAPTURED", "the next send goes out once the drop is settled");
    assert.equal(c.sent[1].nonce, 7, "the dropped nonce is reused, the dropped bytes are never resent");
  });

  test("an unwritable or corrupt journal sends nothing; a non-local signer cannot send armed", async () => {
    const throwing = { ...fs, fsyncSync: () => { throw new Error("EIO"); } };
    const j = createPendingJournal(path.join(tmp("io"), "pending_tx.json"), { fsImpl: throwing });
    assert.equal(j.write({ hash: `0x${"ab".repeat(32)}`, nonce: 1, from: rand(), gasLimit: "1", maxFeePerGas: "1" }), false);
    assert.equal(createNonceMark(path.join(tmp("io2"), "m.json"), { fsImpl: throwing }).write(3), false);
    const c = chain();
    const dir = tmp("corrupt");
    fs.writeFileSync(path.join(dir, "pending_tx.json"), "{not json");
    const r = await keeper(c, { dir }).k.maybeExecute(plan(), gctx());
    assert.equal(r.status, "SKIP_PENDING_TX_UNRECONCILED");
    assert.match(r.reason, /PENDING_TX_RECORD_CORRUPT/);
    const remote = { getAddress: async () => rand(), provider: c.provider(tmp("x")) };   // e.g. a JsonRpcSigner: signs remotely
    const k2 = createKeeper({ rpc, config: loadConfig({ APEX_MAX_DAILY_GAS_HYPE: "5" }), artifact: art, signer: remote, mids: async () => ({}), stateDir: tmp("r"), borrowerCachePath: path.join(tmp("r2"), "b.json"), poolsList: [] });
    k2.state.exec = { address: EXEC, from: rand(), overrides: null, virtual: false };
    k2.state.armed = true;
    assert.equal((await k2.maybeExecute(plan(), gctx())).status, "SKIP_SIGNER_NOT_LOCAL");
    assert.equal(c.sent.length, 0);
  });

  test("isMinedReceiptFor accepts ethers and raw receipts for exactly that hash, and nothing else", () => {
    const h = `0x${"cd".repeat(32)}`;
    assert.equal(isMinedReceiptFor({ hash: h, blockNumber: 5, gasUsed: 21_000n, status: 1 }, h), true);
    assert.equal(isMinedReceiptFor({ transactionHash: h.toUpperCase().replace("0X", "0x"), blockNumber: "0x5", gasUsed: "0x5208", status: "0x0" }, h), true);
    for (const bad of [null, {}, [], { hash: h }, { hash: ethers.ZeroHash, blockNumber: 5, gasUsed: 1n, status: 1 },
      { hash: h, blockNumber: 0, gasUsed: 1n, status: 1 }, { hash: h, blockNumber: 5, gasUsed: 0n, status: 1 }, { hash: h, blockNumber: 5, gasUsed: 1n, status: 2 },
      { hash: h, blockNumber: 5, gasUsed: 1n, status: null }]) {
      assert.equal(isMinedReceiptFor(bad, h), false, JSON.stringify(bad, (_, v) => (typeof v === "bigint" ? String(v) : v)));
    }
  });
});

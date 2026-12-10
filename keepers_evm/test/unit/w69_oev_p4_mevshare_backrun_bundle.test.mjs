/**
 * OEV P4 (lane-b, ships disarmed): the shared EVM signer's MEV-Share backrun submit path.
 *
 *   - submitBackrunBundle sends ONE mev_sendBundle v0.1 { inclusion: {block, maxBlock}, body: [{hash: target},
 *     {tx: ours, canRevert: false}] } (no privacy: {hash} bodies may not use it) to the pinned Flashbots relay, signed
 *     with the dedicated reputation key (X-Flashbots-Signature), never the funds key;
 *   - two flags (<armedKey> and <PREFIX>_BACKRUN_BUNDLE_ARMED, both exactly "1") and an owner cap
 *     <PREFIX>_BUNDLE_ONLY_MAX_BID_WEI_<chainId> (ships 0 = refuse) gate it; every refusal happens before any I/O;
 *   - lookup first: the journal record is durable before the POST; the same bundle after a restart is refused, never
 *     resent; a failed send counts as spent;
 *   - eth_sendBundle never carries a {hash} reference (BUNDLE_HASH_NEEDS_MEVSHARE); the multi-builder fan-out plan
 *     side is in w67max_backrun_multihop_auction_engine.test.mjs.
 * Field names: docs.flashbots.net/flashbots-auction/advanced/rpc-endpoint (mev_sendBundle) and
 * docs.flashbots.net/flashbots-mev-share/searchers/understanding-bundles.
 *
 * Offline: throwaway keys, a recording mock fetch, temp dirs. Nothing is sent anywhere.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";
import { GWEI, tempDir, testKey } from "./live_harness.mjs";

const FUNDS = S.createSigner(testKey("p4-funds"));
const AUTH = S.createSigner(testKey("p4-reputation"));
const TARGET = `0x${"5a".repeat(32)}`;
const EXECUTOR = `0x${"e1".repeat(20)}`;
const CAP = 10n ** 17n; // 0.1 ETH
const ARMED = { KEEPER_LIVE_ARMED: "1", KEEPER_BACKRUN_BUNDLE_ARMED: "1", KEEPER_BUNDLE_ONLY_MAX_BID_WEI_1: CAP.toString() };
const BUNDLE_HASH = `0x${"bb".repeat(32)}`;

/** Our signed backrun tx (funds key): 400k gas, 100 gwei priority (bid 0.04 ETH), 30 gwei base-fee headroom. */
function ourTx(over = {}) {
  return FUNDS.signEip1559({
    chainId: 1n, nonce: 7n, maxPriorityFeePerGas: 100n * GWEI, maxFeePerGas: 130n * GWEI, gasLimit: 400_000n, to: EXECUTOR,
    value: 0n, data: "0x12345678", ...over,
  });
}

function recordingFetch({ answer = () => ({ jsonrpc: "2.0", id: 1, result: { bundleHash: BUNDLE_HASH } }), fail = false } = {}) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, headers: init.headers, body: init.body });
    if (fail) throw new TypeError("network down");
    const json = answer(JSON.parse(init.body));
    return { status: 200, ok: true, text: async () => JSON.stringify(json) };
  };
  return { calls, fetchImpl };
}

function setup({
  env = ARMED, chainId = 1, fetch = recordingFetch(), dir = tempDir("apex-oev-p4-"), journal, haltFiles = [], authSigner = AUTH,
  maxTxCostWei = 6n * 10n ** 16n, signerAddresses = [FUNDS.address],
} = {}) {
  const j = journal ?? S.createPendingJournal(path.join(dir, "live_pending_tx_1.json"));
  const sub = S.createBackrunBundleSubmitter({
    env, prefix: "KEEPER", armedKey: "KEEPER_LIVE_ARMED", chainId, authSigner, signerAddresses, journal: j, maxTxCostWei, haltFiles,
    fetchImpl: fetch.fetchImpl, now: () => 1_700_000_000_000, claimDir: dir,
  });
  return { sub, fetch, dir, journal: j };
}

const args = (signed, over = {}) => ({
  targetTxHash: TARGET, rawTx: signed.rawTx, block: 21_000_001n, maxBlock: 21_000_003n, headBlock: 21_000_000n, coinbaseBidWei: 0n, ...over,
});
const refusal = (code) => (err) => err instanceof S.LiveSignerError && err.code === code;
const cleanup = (dir) => fs.rmSync(dir, { recursive: true, force: true });

test("golden: the exact mev_sendBundle JSON-RPC body per the Flashbots docs, to the pinned relay", async () => {
  const { sub, fetch, dir } = setup();
  try {
    const signed = ourTx();
    const r = await sub.submitBackrunBundle(args(signed));
    assert.equal(r.ok, true);
    assert.equal(r.bundleHash, BUNDLE_HASH);
    assert.equal(fetch.calls.length, 1);
    assert.equal(fetch.calls[0].url, "https://relay.flashbots.net");
    const expected = `{"jsonrpc":"2.0","id":1,"method":"mev_sendBundle","params":[{"version":"v0.1",`
      + `"inclusion":{"block":"0x1406f41","maxBlock":"0x1406f43"},`
      + `"body":[{"hash":"${TARGET}"},{"tx":"${signed.rawTx}","canRevert":false}]}]}`;
    assert.equal(fetch.calls[0].body, expected);
    const p = JSON.parse(fetch.calls[0].body).params[0];
    assert.deepEqual(Object.keys(p), ["version", "inclusion", "body"], "no privacy (forbidden with {hash}) and no validity");
    assert.equal(p.body.length, 2, "exactly one backrun tx after the target");
    assert.equal(r.bundleId, S.backrunBundleId(TARGET, signed.txHash, 21_000_001n));
    assert.equal(sub.capabilities.backrunBundle, true);
  } finally {
    cleanup(dir);
  }
});

test("X-Flashbots-Signature is computed with the reputation key only, over the exact body", async () => {
  const { sub, fetch, dir } = setup();
  try {
    await sub.submitBackrunBundle(args(ourTx()));
    const { headers, body } = fetch.calls[0];
    const header = headers["X-Flashbots-Signature"];
    assert.equal(S.verifyFlashbotsSignatureHeader(header, body), AUTH.address);
    assert.ok(header.startsWith(`${AUTH.address}:`));
    assert.notEqual(AUTH.address, FUNDS.address);
    assert.ok(!header.includes(FUNDS.address) && !header.toLowerCase().includes(FUNDS.address.slice(2).toLowerCase()));
    assert.equal(S.verifyFlashbotsSignatureHeader(header, `${body} `), null, "bound to the exact bytes");
  } finally {
    cleanup(dir);
  }
  // the funds key as the reputation key is refused at construction (round 2: against every configured funds key)
  assert.throws(() => setup({ authSigner: FUNDS }), refusal("RELAY_AUTH_IS_FUNDS_KEY"));
  assert.throws(() => setup({ authSigner: null }), refusal("NO_RELAY_AUTH"));
});

test("flags: anything but both flags exactly '1' never journals and never calls the transport", async () => {
  const cases = [
    {}, { KEEPER_LIVE_ARMED: "1" }, { KEEPER_BACKRUN_BUNDLE_ARMED: "1" },
    { KEEPER_LIVE_ARMED: "0", KEEPER_BACKRUN_BUNDLE_ARMED: "1" }, { KEEPER_LIVE_ARMED: "1", KEEPER_BACKRUN_BUNDLE_ARMED: "0" },
    { KEEPER_LIVE_ARMED: "1", KEEPER_BACKRUN_BUNDLE_ARMED: "true" }, { KEEPER_LIVE_ARMED: "1", KEEPER_BACKRUN_BUNDLE_ARMED: " 1" },
  ];
  for (const flags of cases) {
    const env = { KEEPER_BUNDLE_ONLY_MAX_BID_WEI_1: CAP.toString(), ...flags };
    const { sub, fetch, dir } = setup({ env });
    try {
      await assert.rejects(sub.submitBackrunBundle(args(ourTx())), refusal("BACKRUN_BUNDLE_DISARMED"), JSON.stringify(flags));
      assert.equal(fetch.calls.length, 0);
      assert.equal(fs.existsSync(path.join(dir, "live_pending_tx_1.json")), false, "nothing journaled");
    } finally {
      cleanup(dir);
    }
  }
  // flags are read at call time: flipping the own flag to 0 disarms a live submitter
  const env = { ...ARMED };
  const { sub, fetch, dir } = setup({ env });
  try {
    env.KEEPER_BACKRUN_BUNDLE_ARMED = "0";
    await assert.rejects(sub.submitBackrunBundle(args(ourTx())), refusal("BACKRUN_BUNDLE_DISARMED"));
    assert.equal(fetch.calls.length, 0);
  } finally {
    cleanup(dir);
  }
});

test("caps: bundleOnlyMaxBidWei ships 0 (refuse), bid = gasLimit x priority + coinbase, worst-case fee capped", async () => {
  const run = async (env, tx, over = {}, setupOver = {}) => {
    const s = setup({ env, ...setupOver });
    try {
      return await s.sub.submitBackrunBundle(args(tx, over)).then((r) => ({ r, calls: s.fetch.calls.length }), (err) => ({ err, calls: s.fetch.calls.length }));
    } finally {
      cleanup(s.dir);
    }
  };
  const { KEEPER_BUNDLE_ONLY_MAX_BID_WEI_1: _, ...noCap } = ARMED;
  let o = await run(noCap, ourTx());
  assert.ok(refusal("BUNDLE_BID_CAP_ZERO")(o.err));
  assert.equal(o.calls, 0);
  o = await run({ ...ARMED, KEEPER_BUNDLE_ONLY_MAX_BID_WEI_1: "0" }, ourTx());
  assert.ok(refusal("BUNDLE_BID_CAP_ZERO")(o.err));
  o = await run({ ...ARMED, KEEPER_BUNDLE_ONLY_MAX_BID_WEI_1: "0.1" }, ourTx());
  assert.ok(refusal("CONFIG_INVALID")(o.err));
  const bid = 400_000n * 100n * GWEI; // 0.04 ETH
  o = await run({ ...ARMED, KEEPER_BUNDLE_ONLY_MAX_BID_WEI_1: (bid - 1n).toString() }, ourTx());
  assert.ok(refusal("BUNDLE_BID_ABOVE_CAP")(o.err));
  assert.equal(o.calls, 0);
  o = await run({ ...ARMED, KEEPER_BUNDLE_ONLY_MAX_BID_WEI_1: bid.toString() }, ourTx());
  assert.equal(o.r.ok, true, "bid exactly at the cap passes");
  assert.equal(o.r.bidWei, bid);
  o = await run({ ...ARMED, KEEPER_BUNDLE_ONLY_MAX_BID_WEI_1: bid.toString() }, ourTx(), { coinbaseBidWei: 1n });
  assert.ok(refusal("BUNDLE_BID_ABOVE_CAP")(o.err), "a declared coinbase bid counts toward the cap");
  // worst-case fee 400k x 130 gwei = 0.052 ETH: one wei under it refuses, exactly at it passes
  o = await run(ARMED, ourTx(), {}, { maxTxCostWei: 400_000n * 130n * GWEI - 1n });
  assert.ok(refusal("TX_COST_ABOVE_CAP")(o.err));
  assert.equal(o.calls, 0);
  o = await run(ARMED, ourTx(), {}, { maxTxCostWei: 400_000n * 130n * GWEI });
  assert.equal(o.r.ok, true);
  assert.throws(() => setup({ maxTxCostWei: 0n }), refusal("CONFIG_INVALID"));
});

test("eth_sendBundle refuses a {hash} reference before any I/O; a signed raw tx is sent exactly as before", async () => {
  assert.equal(S.ethSendBundleTxProblem({ hash: TARGET }), "BUNDLE_HASH_NEEDS_MEVSHARE");
  assert.equal(S.ethSendBundleTxProblem(TARGET), "BUNDLE_HASH_NEEDS_MEVSHARE");
  assert.equal(S.ethSendBundleTxProblem({ tx: "0x02" }), "BUNDLE_TX_NOT_RAW");
  assert.equal(S.ethSendBundleTxProblem("0x"), "BUNDLE_TX_NOT_RAW");
  assert.equal(S.ethSendBundleTxProblem(ourTx().rawTx), null);
  const fetch = recordingFetch({ answer: (req) => ({ jsonrpc: "2.0", id: req.id, result: { bundleHash: BUNDLE_HASH } }) });
  const relays = S.parseRelayList("flashbots=https://relay.flashbots.net|eth_sendBundle");
  const submitter = S.createSubmitter({ chainId: 1, mode: "relays", relays, authSigner: AUTH, fetchImpl: fetch.fetchImpl, bundleBlocks: 2 });
  for (const rawTx of [{ hash: TARGET }, TARGET]) {
    const r = await submitter.submit({ rawTx, txHash: TARGET, headBlock: 100n });
    assert.equal(r.ok, false);
    assert.deepEqual(r.results.map((x) => x.code), ["BUNDLE_HASH_NEEDS_MEVSHARE"]);
    assert.equal(fetch.calls.length, 0, "never reaches the relay");
  }
  const signed = ourTx();
  const r = await submitter.submit({ rawTx: signed.rawTx, txHash: signed.txHash, headBlock: 100n });
  assert.equal(r.ok, true);
  assert.deepEqual(fetch.calls.map((c) => JSON.parse(c.body).params[0]), [
    { txs: [signed.rawTx], blockNumber: "0x65", revertingTxHashes: [] },
    { txs: [signed.rawTx], blockNumber: "0x66", revertingTxHashes: [] },
  ]);
  // mev_sendBundle is never a configurable generic relay method (it would carry a bare raw tx)
  assert.throws(() => S.parseRelayList("x=https://relay.flashbots.net|mev_sendBundle"), refusal("RELAYS_INVALID"));
});

test("restart idempotency: journal first, the same bundle is never resent, a failed send counts as spent", async () => {
  const dir = tempDir("apex-oev-p4-restart-");
  try {
    const file = path.join(dir, "live_pending_tx_1.json");
    const signed = ourTx();
    const first = setup({ dir });
    const fetchSeen = [];
    const wrapped = { calls: first.fetch.calls, fetchImpl: async (url, init) => {
      fetchSeen.push(JSON.parse(fs.readFileSync(file, "utf8")).status); // journaled before the first byte leaves
      return first.fetch.fetchImpl(url, init);
    } };
    const a = setup({ dir, fetch: wrapped });
    const r = await a.sub.submitBackrunBundle(args(signed));
    assert.equal(r.ok, true);
    assert.deepEqual(fetchSeen, ["SENDING"]);
    const rec = JSON.parse(fs.readFileSync(file, "utf8"));
    assert.equal(rec.status, "SENT");
    assert.equal(rec.bundleId, r.bundleId);
    assert.equal(rec.hash, signed.txHash);
    assert.equal(rec.targetTxHash, TARGET);
    // "restart": a fresh journal + submitter over the same file
    const b = setup({ dir });
    await assert.rejects(b.sub.submitBackrunBundle(args(signed)), refusal("BACKRUN_ALREADY_SENT"));
    await assert.rejects(b.sub.submitBackrunBundle(args(ourTx({ nonce: 8n }))), refusal("BACKRUN_JOURNAL_BLOCKED"), "a new nonce for the same target is blocked too");
    assert.equal(b.fetch.calls.length, 0);
    assert.equal(first.fetch.calls.length, 1, "exactly one POST across the restart");
  } finally {
    cleanup(dir);
  }
  // transport failure: counted as spent, the record stays, no retry
  const f = setup({ fetch: recordingFetch({ fail: true }) });
  try {
    const r = await f.sub.submitBackrunBundle(args(ourTx()));
    assert.deepEqual([r.ok, r.code], [false, "TRANSPORT_ERROR"]);
    assert.equal(JSON.parse(fs.readFileSync(path.join(f.dir, "live_pending_tx_1.json"), "utf8")).status, "SEND_FAILED");
    await assert.rejects(f.sub.submitBackrunBundle(args(ourTx())), refusal("BACKRUN_ALREADY_SENT"));
    assert.equal(f.fetch.calls.length, 1);
  } finally {
    cleanup(f.dir);
  }
  // a journal that cannot be written means nothing is sent
  const w = setup({ journal: { load() {}, record: () => null, blockReason: () => null, write: () => false, update: () => false } });
  try {
    await assert.rejects(w.sub.submitBackrunBundle(args(ourTx())), refusal("JOURNAL_WRITE_FAILED"));
    assert.equal(w.fetch.calls.length, 0);
  } finally {
    cleanup(w.dir);
  }
});

test("malformed target hash, bad tx, stale or wide windows, other chains and HALT all refuse before any I/O", async () => {
  const signed = ourTx();
  const bad = [
    [{ targetTxHash: undefined }, "BACKRUN_TARGET_HASH_INVALID"],
    [{ targetTxHash: "0x1234" }, "BACKRUN_TARGET_HASH_INVALID"],
    [{ targetTxHash: `0x${"zz".repeat(32)}` }, "BACKRUN_TARGET_HASH_INVALID"],
    [{ targetTxHash: `0x${"0".repeat(64)}` }, "BACKRUN_TARGET_HASH_INVALID"],
    [{ targetTxHash: `${TARGET}00` }, "BACKRUN_TARGET_HASH_INVALID"],
    [{ targetTxHash: TARGET.slice(2) }, "BACKRUN_TARGET_HASH_INVALID"],
    [{ targetTxHash: { hash: TARGET } }, "BACKRUN_TARGET_HASH_INVALID"],
    [{ targetTxHash: signed.txHash }, "BACKRUN_TARGET_IS_OURS"],
    [{ rawTx: { tx: signed.rawTx } }, "BACKRUN_TX_INVALID"],
    [{ rawTx: TARGET }, "BACKRUN_TX_INVALID"],
    [{ rawTx: signed.rawTx.slice(0, -4) }, "BACKRUN_TX_INVALID"],
    [{ rawTx: ourTx({ chainId: 8453n }).rawTx }, "BACKRUN_TX_CHAIN_MISMATCH"],
    [{ block: 21_000_000n }, "BACKRUN_TARGET_BLOCK_STALE"],
    [{ block: 21_000_001n, maxBlock: 21_000_005n }, "BACKRUN_BLOCK_WINDOW_INVALID"],
    [{ block: 21_000_002n, maxBlock: 21_000_001n }, "BACKRUN_BLOCK_WINDOW_INVALID"],
    [{ block: 21_000_001 }, "BACKRUN_INPUT_INVALID"],
    [{ coinbaseBidWei: -1n }, "BACKRUN_INPUT_INVALID"],
  ];
  for (const [over, code] of bad) {
    const { sub, fetch, dir } = setup();
    try {
      await assert.rejects(sub.submitBackrunBundle(args(signed, over)), refusal(code), JSON.stringify(over, (_, v) => (typeof v === "bigint" ? `${v}` : v)));
      assert.equal(fetch.calls.length, 0);
    } finally {
      cleanup(dir);
    }
  }
  // the upper-case form of a valid hash is accepted and sent lower-case
  const ok = setup();
  try {
    const r = await ok.sub.submitBackrunBundle(args(signed, { targetTxHash: TARGET.toUpperCase().replace("0X", "0x") }));
    assert.equal(r.targetTxHash, TARGET);
  } finally {
    cleanup(ok.dir);
  }
  const other = setup({ chainId: 8453 });
  try {
    await assert.rejects(other.sub.submitBackrunBundle(args(signed)), refusal("MEVSHARE_CHAIN_UNSUPPORTED"));
    assert.equal(other.fetch.calls.length, 0);
  } finally {
    cleanup(other.dir);
  }
  const dir = tempDir("apex-oev-p4-halt-");
  try {
    const halt = path.join(dir, "HALT");
    fs.writeFileSync(halt, "");
    const h = setup({ dir, haltFiles: [halt] });
    await assert.rejects(h.sub.submitBackrunBundle(args(signed)), refusal("HALTED"));
    assert.equal(h.fetch.calls.length, 0);
  } finally {
    cleanup(dir);
  }
});

// ---------------------------------------------------------------------------------------------------------------
// Round 2 (Codex REQUEST_CHANGES at 564b32bc): one regression test per reproduced finding; each fails on 564b32bc
// ---------------------------------------------------------------------------------------------------------------
const FEE_RECIPIENT = `0x${"fe".repeat(20)}`;

test("round 2 / finding 1: the per-tx cost cap bounds gasLimit x maxFeePerGas, not only the fee headroom over the tip", async () => {
  // Codex numbers: 21k gas, maxFee 130 gwei, priority 100 gwei, cap 630,000 gwei. At a 100 gwei base fee the tx is
  // still valid and pays 2.1e15 wei of base fee alone; the old check bounded only 21k x 30 gwei = 6.3e14.
  const tx = ourTx({ gasLimit: 21_000n, to: FEE_RECIPIENT, data: "0x" });
  const s = setup({ maxTxCostWei: 21_000n * 30n * GWEI });
  try {
    await assert.rejects(s.sub.submitBackrunBundle(args(tx)), refusal("TX_COST_ABOVE_CAP"));
    assert.equal(s.fetch.calls.length, 0);
    assert.equal(fs.existsSync(path.join(s.dir, "live_pending_tx_1.json")), false, "nothing journaled");
  } finally {
    cleanup(s.dir);
  }
  const ok = setup({ maxTxCostWei: 21_000n * 130n * GWEI });
  try {
    assert.equal((await ok.sub.submitBackrunBundle(args(tx))).ok, true, "a cap covering the worst case passes");
  } finally {
    cleanup(ok.dir);
  }
});

test("round 2 / finding 2: a direct native payment must be declared as coinbaseBidWei and counts toward the bid cap", async () => {
  // Codex fixture: 21k gas x 100 gwei tip = 2.1e15 wei bid exactly at the cap, plus 1 wei of value to the fee recipient
  const tx = ourTx({ gasLimit: 21_000n, to: FEE_RECIPIENT, data: "0x", value: 1n });
  const cap = 21_000n * 100n * GWEI;
  const env = { ...ARMED, KEEPER_BUNDLE_ONLY_MAX_BID_WEI_1: cap.toString() };
  const cases = [
    [{ coinbaseBidWei: undefined }, "BACKRUN_COINBASE_UNDECLARED"], // omitted: undeclared, never assumed 0
    [{ coinbaseBidWei: 0n }, "BACKRUN_COINBASE_UNBOUNDED"], // declared 0 but the tx moves 1 wei
    [{ coinbaseBidWei: 1n }, "BUNDLE_BID_ABOVE_CAP"], // declared: 2.1e15 + 1 > cap
  ];
  for (const [over, code] of cases) {
    const s = setup({ env });
    try {
      const a = args(tx, over);
      if (over.coinbaseBidWei === undefined) delete a.coinbaseBidWei;
      await assert.rejects(s.sub.submitBackrunBundle(a), refusal(code), code);
      assert.equal(s.fetch.calls.length, 0);
    } finally {
      cleanup(s.dir);
    }
  }
  const s = setup({ env: { ...env, KEEPER_BUNDLE_ONLY_MAX_BID_WEI_1: (cap + 1n).toString() } });
  try {
    const r = await s.sub.submitBackrunBundle(args(tx, { coinbaseBidWei: 1n }));
    assert.deepEqual([r.ok, r.bidWei], [true, cap + 1n], "the declared payment is inside the accounted bid");
  } finally {
    cleanup(s.dir);
  }
});

test("round 2 / finding 3: HALT or a disarm landing during the journal write stops the POST; the unsent record is settled", async () => {
  for (const variant of ["halt", "disarm", "halt-no-settle"]) {
    const dir = tempDir("apex-oev-p4-late-");
    try {
      const file = path.join(dir, "live_pending_tx_1.json");
      const halt = path.join(dir, "HALT");
      const env = { ...ARMED };
      const real = S.createPendingJournal(file);
      const journal = {
        file, load: () => real.load(), record: () => real.record(), blockReason: () => real.blockReason(), update: (p) => real.update(p),
        write(rec) {
          const ok = real.write(rec); // the durable SENDING record exists...
          if (variant === "disarm") env.KEEPER_BACKRUN_BUNDLE_ARMED = "0";
          else fs.writeFileSync(halt, ""); // ...and the operator HALTs right after it
          return ok;
        },
        ...(variant === "halt-no-settle" ? {} : { settle: (h) => real.settle(h) }),
      };
      const s = setup({ dir, env, journal, haltFiles: [halt] });
      await assert.rejects(s.sub.submitBackrunBundle(args(ourTx())), refusal(variant === "disarm" ? "BACKRUN_BUNDLE_DISARMED" : "HALTED"), variant);
      assert.equal(s.fetch.calls.length, 0, `${variant}: no POST`);
      if (variant === "halt-no-settle") assert.equal(JSON.parse(fs.readFileSync(file, "utf8")).status, "NOT_SENT");
      else assert.equal(fs.existsSync(file), false, `${variant}: the provably unsent record is settled`);
    } finally {
      cleanup(dir);
    }
  }
});

test("round 2 / finding 4: two processes that both loaded an empty journal POST the same bundle id at most once", async () => {
  const dir = tempDir("apex-oev-p4-race-");
  try {
    const file = path.join(dir, "live_pending_tx_1.json");
    const signed = ourTx();
    // process B loads BEFORE process A writes (the Codex barrier): its in-memory view stays "no record"
    const realB = S.createPendingJournal(file);
    realB.load();
    const staleB = { file, load() {}, record: () => realB.record(), blockReason: () => realB.blockReason(), write: (r) => realB.write(r), update: (p) => realB.update(p) };
    const a = setup({ dir });
    const b = setup({ dir, journal: staleB });
    const ra = await a.sub.submitBackrunBundle(args(signed));
    assert.equal(ra.ok, true);
    await assert.rejects(b.sub.submitBackrunBundle(args(signed)), refusal("BACKRUN_ALREADY_CLAIMED"));
    assert.equal(a.fetch.calls.length + b.fetch.calls.length, 1, "exactly one POST of the bundle id");
    assert.equal(JSON.parse(fs.readFileSync(file, "utf8")).status, "SENT", "B never overwrote A's record");
    const claims = fs.readdirSync(dir).filter((n) => n.startsWith(".backrun_claim_1_"));
    assert.deepEqual(claims, [`.backrun_claim_1_${ra.bundleId.slice(2)}.json`]);
    // the claim outlives a settled journal: the same bundle id is never resent
    const reconciler = S.createPendingJournal(file);
    reconciler.load();
    assert.equal(reconciler.settle(signed.txHash), true);
    assert.equal(fs.existsSync(file), false);
    const c = setup({ dir });
    await assert.rejects(c.sub.submitBackrunBundle(args(signed)), refusal("BACKRUN_ALREADY_CLAIMED"));
    assert.equal(c.fetch.calls.length, 0);
  } finally {
    cleanup(dir);
  }
  // a claim that cannot be created (not EEXIST) sends nothing and journals nothing
  const failing = { ...fs, openSync: () => { throw Object.assign(new Error("denied"), { code: "EACCES" }); } };
  const dir2 = tempDir("apex-oev-p4-claimfail-");
  try {
    const sub = S.createBackrunBundleSubmitter({
      env: ARMED, prefix: "KEEPER", armedKey: "KEEPER_LIVE_ARMED", chainId: 1, authSigner: AUTH, signerAddresses: [FUNDS.address],
      journal: S.createPendingJournal(path.join(dir2, "live_pending_tx_1.json")), maxTxCostWei: 6n * 10n ** 16n, haltFiles: [],
      fetchImpl: recordingFetch().fetchImpl, fsImpl: failing, claimDir: dir2,
    });
    await assert.rejects(sub.submitBackrunBundle(args(ourTx())), refusal("BACKRUN_CLAIM_FAILED"));
    assert.equal(fs.existsSync(path.join(dir2, "live_pending_tx_1.json")), false);
  } finally {
    cleanup(dir2);
  }
});

test("round 2 / finding 5: the reputation key may be NO configured funds key, and the tx must come from one", async () => {
  const OTHER = S.createSigner(testKey("p4-other-funds"));
  // Codex repro: funds wallet as authSigner, raw tx from a different wallet of the same bot
  assert.throws(() => setup({ authSigner: FUNDS, signerAddresses: [FUNDS.address, OTHER.address] }), refusal("RELAY_AUTH_IS_FUNDS_KEY"));
  assert.throws(() => setup({ authSigner: OTHER, signerAddresses: [FUNDS.address, OTHER.address.toUpperCase().replace("0X", "0x")] }), refusal("RELAY_AUTH_IS_FUNDS_KEY"));
  for (const bad of [null, [], ["0x1234"], "0xabc"]) assert.throws(() => setup({ signerAddresses: bad }), refusal("CONFIG_INVALID"));
  const s = setup({ signerAddresses: [FUNDS.address] });
  try {
    const foreign = OTHER.signEip1559({ chainId: 1n, nonce: 0n, maxPriorityFeePerGas: GWEI, maxFeePerGas: 2n * GWEI, gasLimit: 21_000n, to: EXECUTOR, value: 0n, data: "0x" });
    await assert.rejects(s.sub.submitBackrunBundle(args(foreign)), refusal("BACKRUN_TX_SIGNER_UNKNOWN"));
    assert.equal(s.fetch.calls.length, 0);
  } finally {
    cleanup(s.dir);
  }
});

/** One loopback HTTP server; `handler(req, body)` -> { status, headers, body }. */
async function loopback(handler) {
  const hits = [];
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (c) => { body += c; });
    req.on("end", () => {
      hits.push({ method: req.method, headers: req.headers, body });
      const out = handler(req, body);
      res.writeHead(out.status, { "content-type": "application/json", ...(out.headers ?? {}) });
      res.end(out.body ?? "");
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  return { hits, url: `http://127.0.0.1:${server.address().port}/`, close: () => new Promise((resolve) => server.close(resolve)) };
}

test("round 2 / finding 6: a 307 from the pinned relay is a failed send; the signed body never reaches another origin", async () => {
  const other = await loopback(() => ({ status: 200, body: JSON.stringify({ jsonrpc: "2.0", id: 1, result: { bundleHash: BUNDLE_HASH } }) }));
  const relay = await loopback(() => ({ status: 307, headers: { location: other.url } }));
  const dir = tempDir("apex-oev-p4-redirect-");
  try {
    // Node's native fetch, with only the first connection swapped from the pinned relay to the loopback double
    const fetch = { calls: [], fetchImpl: async (url, init) => {
      fetch.calls.push({ url, init });
      assert.equal(url, S.MEVSHARE_RELAY_URL);
      return globalThis.fetch(relay.url, init);
    } };
    const s = setup({ dir, fetch });
    const r = await s.sub.submitBackrunBundle(args(ourTx()));
    assert.deepEqual([r.ok, r.code], [false, "REDIRECT_REFUSED"]);
    assert.equal(fetch.calls[0].init.redirect, "manual");
    assert.equal(relay.hits.length, 1);
    assert.equal(other.hits.length, 0, "neither the signed tx nor X-Flashbots-Signature was forwarded");
    assert.equal(JSON.parse(fs.readFileSync(path.join(dir, "live_pending_tx_1.json"), "utf8")).status, "SEND_FAILED", "journaled as spent");
    await assert.rejects(s.sub.submitBackrunBundle(args(ourTx())), refusal("BACKRUN_ALREADY_SENT"), "never resent");
    assert.equal(relay.hits.length, 1);
  } finally {
    cleanup(dir);
    await relay.close();
    await other.close();
  }
  // postJson: noRedirect turns any 3xx / opaque redirect into a classified transport error; the default is unchanged
  for (const res of [{ status: 301 }, { status: 308 }, { status: 0, type: "opaqueredirect" }]) {
    const err = await S.postJson("https://relay.flashbots.net", "{}", { noRedirect: true, fetchImpl: async () => ({ ...res, text: async () => "{}" }) }).catch((e) => e);
    assert.equal(S.submitErrorCode(err), "REDIRECT_REFUSED", JSON.stringify(res));
  }
  let seen;
  await S.postJson("https://x.invalid", "{}", { fetchImpl: async (_u, init) => { seen = init; return { status: 200, ok: true, text: async () => "{}" }; } });
  assert.equal(Object.hasOwn(seen, "redirect"), false, "other callers keep their fetch defaults");
});

// ---------------------------------------------------------------------------------------------------------------
// Round 3 (Codex REQUEST_CHANGES at 49ed30e8): a provably unsent (NOT_SENT) record blocks nothing; unknown sends still do
// ---------------------------------------------------------------------------------------------------------------
test("round 3: a NOT_SENT record (refused before the POST) blocks no other bundle after a restart; its own id stays claimed", async () => {
  const dir = tempDir("apex-oev-p4-notsent-");
  try {
    const file = path.join(dir, "live_pending_tx_1.json");
    const env = { ...ARMED };
    const first = ourTx();
    // Codex case: the five-method adapter (no settle) writes the journal, then the bundle flag flips before dispatch
    const real = S.createPendingJournal(file);
    const journal = {
      file, load: () => real.load(), record: () => real.record(), blockReason: () => real.blockReason(), update: (p) => real.update(p),
      write(rec) {
        const ok = real.write(rec);
        env.KEEPER_BACKRUN_BUNDLE_ARMED = "0";
        return ok;
      },
    };
    const a = setup({ dir, env, journal });
    await assert.rejects(a.sub.submitBackrunBundle(args(first)), refusal("BACKRUN_BUNDLE_DISARMED"));
    assert.equal(a.fetch.calls.length, 0, "zero POSTs");
    assert.equal(JSON.parse(fs.readFileSync(file, "utf8")).status, "NOT_SENT", "the unsent record is kept on disk as evidence");
    // "restart" with the flag restored: a fresh standard journal + submitter on the same path
    env.KEEPER_BACKRUN_BUNDLE_ARMED = "1";
    const fresh = S.createPendingJournal(file);
    fresh.load();
    assert.equal(fresh.blockReason(), null, "a provably unsent record never blocks the signer's next nonce");
    assert.equal(fresh.record(), null);
    const b = setup({ dir, env });
    const second = ourTx({ nonce: 8n });
    const r = await b.sub.submitBackrunBundle(args(second));
    assert.equal(r.ok, true, "a different nonce and bundle id proceeds");
    assert.equal(b.fetch.calls.length, 1, "exactly one POST: the second bundle");
    const rec = JSON.parse(fs.readFileSync(file, "utf8"));
    assert.deepEqual([rec.status, rec.hash, rec.bundleId], ["SENT", second.txHash, r.bundleId]);
    // the refused bundle id keeps its claim: never POSTed by a later process either
    const c = setup({ dir, env });
    await assert.rejects(c.sub.submitBackrunBundle(args(first)), (err) => err instanceof S.LiveSignerError
      && ["BACKRUN_ALREADY_CLAIMED", "BACKRUN_JOURNAL_BLOCKED"].includes(err.code));
    assert.equal(c.fetch.calls.length, 0);
    assert.ok(fs.existsSync(path.join(dir, `.backrun_claim_1_${S.backrunBundleId(TARGET, first.txHash, 21_000_001n).slice(2)}.json`)));
  } finally {
    cleanup(dir);
  }
  // with the journal settled, the refused id alone hits its claim (BACKRUN_ALREADY_CLAIMED), zero POSTs
  const dir2 = tempDir("apex-oev-p4-notsent-claim-");
  try {
    const file = path.join(dir2, "live_pending_tx_1.json");
    const env = { ...ARMED };
    const real = S.createPendingJournal(file);
    const journal = {
      file, load: () => real.load(), record: () => real.record(), blockReason: () => real.blockReason(), update: (p) => real.update(p),
      write(rec) { const ok = real.write(rec); env.KEEPER_BACKRUN_BUNDLE_ARMED = "0"; return ok; },
    };
    const signed = ourTx();
    await assert.rejects(setup({ dir: dir2, env, journal }).sub.submitBackrunBundle(args(signed)), refusal("BACKRUN_BUNDLE_DISARMED"));
    env.KEEPER_BACKRUN_BUNDLE_ARMED = "1";
    const b = setup({ dir: dir2, env });
    await assert.rejects(b.sub.submitBackrunBundle(args(signed)), refusal("BACKRUN_ALREADY_CLAIMED"), "the same bundle id is never POSTed");
    assert.equal(b.fetch.calls.length, 0);
  } finally {
    cleanup(dir2);
  }
});

test("round 3: an UNKNOWN send (crash mid-POST, status SENDING) still blocks every other bundle after a restart", async () => {
  const dir = tempDir("apex-oev-p4-unknown-");
  try {
    const file = path.join(dir, "live_pending_tx_1.json");
    const signed = ourTx();
    // the POST left the process and never answered: the process "dies" with the record at SENDING
    const hung = { calls: [], fetchImpl: (url, init) => { hung.calls.push({ url, body: init.body }); return new Promise(() => {}); } };
    const a = setup({ dir, fetch: hung });
    void a.sub.submitBackrunBundle(args(signed));
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(hung.calls.length, 1);
    assert.equal(JSON.parse(fs.readFileSync(file, "utf8")).status, "SENDING");
    const fresh = S.createPendingJournal(file);
    fresh.load();
    assert.match(fresh.blockReason(), /^PENDING_TX_UNRECONCILED: /, "the signer's next nonce is blocked until reconciled");
    const b = setup({ dir });
    await assert.rejects(b.sub.submitBackrunBundle(args(signed)), refusal("BACKRUN_ALREADY_SENT"));
    await assert.rejects(b.sub.submitBackrunBundle(args(ourTx({ nonce: 8n }))), refusal("BACKRUN_JOURNAL_BLOCKED"));
    assert.equal(b.fetch.calls.length, 0);
  } finally {
    cleanup(dir);
  }
  // NOT_SENT is honoured only on a backrun record: any other record carrying that word still blocks
  const dir2 = tempDir("apex-oev-p4-notsent-other-");
  try {
    const file = path.join(dir2, "live_pending_tx_1.json");
    const j = S.createPendingJournal(file);
    assert.equal(j.write({ hash: ourTx().txHash, nonce: 7, from: FUNDS.address, chainId: 1, status: "NOT_SENT", state: "BROADCAST" }), true);
    const fresh = S.createPendingJournal(file);
    fresh.load();
    assert.match(fresh.blockReason(), /^PENDING_TX_UNRECONCILED: /);
  } finally {
    cleanup(dir2);
  }
});

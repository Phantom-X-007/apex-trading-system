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

function setup({ env = ARMED, chainId = 1, fetch = recordingFetch(), dir = tempDir("apex-oev-p4-"), journal, haltFiles = [], authSigner = AUTH, maxTxCostWei = 5n * 10n ** 16n } = {}) {
  const j = journal ?? S.createPendingJournal(path.join(dir, "live_pending_tx_1.json"));
  const sub = S.createBackrunBundleSubmitter({
    env, prefix: "KEEPER", armedKey: "KEEPER_LIVE_ARMED", chainId, authSigner, journal: j, maxTxCostWei, haltFiles, fetchImpl: fetch.fetchImpl, now: () => 1_700_000_000_000,
  });
  return { sub, fetch, dir, journal: j };
}

const args = (signed, over = {}) => ({ targetTxHash: TARGET, rawTx: signed.rawTx, block: 21_000_001n, maxBlock: 21_000_003n, headBlock: 21_000_000n, ...over });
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
  // the funds key as the reputation key is refused before any I/O
  const bad = setup({ authSigner: FUNDS });
  try {
    await assert.rejects(bad.sub.submitBackrunBundle(args(ourTx())), refusal("RELAY_AUTH_IS_FUNDS_KEY"));
    assert.equal(bad.fetch.calls.length, 0);
  } finally {
    cleanup(bad.dir);
  }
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

test("caps: bundleOnlyMaxBidWei ships 0 (refuse), bid = gasLimit x priority + coinbase, base-fee exposure capped", async () => {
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
  // base-fee part 400k x 30 gwei = 0.012 ETH against a 0.011 ETH per-tx cost cap
  o = await run(ARMED, ourTx(), {}, { maxTxCostWei: 11n * 10n ** 15n });
  assert.ok(refusal("TX_COST_ABOVE_CAP")(o.err));
  assert.equal(o.calls, 0);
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

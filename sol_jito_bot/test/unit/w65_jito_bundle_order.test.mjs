// W65 (lane-b): the Jito Block Engine client refuses non-backrun bundles from the signed bytes before any I/O.
// Throwaway seeds only; fetch is an in-memory mock that counts calls (nothing can broadcast).

import assert from "node:assert/strict";
import test from "node:test";

import * as B from "../../jito_bundle_broadcaster.mjs";
import * as G from "../../jito_bundle_order_guard.mjs";
import * as S from "../../sol_live_tx_signer.mjs";
import { pubkeyFor, seedFor } from "../helpers/fake_solana_network.mjs";

const OURS = S.solanaSignerFromSeed(seedFor("w65-ours"));
const VICTIM = S.solanaSignerFromSeed(seedFor("w65-victim"));
const OTHER = S.solanaSignerFromSeed(seedFor("w65-other"));
const ORACLE = S.solanaSignerFromSeed(seedFor("w65-oracle"));
const POOL = pubkeyFor("w65-pool");
const FEED = pubkeyFor("w65-feed");
const PROGRAM = pubkeyFor("w65-program");
const URL = "https://frankfurt.mainnet.block-engine.jito.wtf";

let salt = 0;
/** A signed legacy (or v0) tx: signer pays, `writable` is writable, PROGRAM is read-only. */
function tx(signer, { writable = POOL, v0 = false } = {}) {
  const keys = [signer.publicKey, writable, PROGRAM].map((k) => S.base58Decode(k));
  const blockhash = Buffer.alloc(32, ++salt);
  const msg = Buffer.concat([v0 ? Buffer.from([0x80]) : Buffer.alloc(0), Buffer.from([1, 0, 1, 3]), ...keys, blockhash, Buffer.from([0]), v0 ? Buffer.from([0]) : Buffer.alloc(0)]);
  return Buffer.concat([Buffer.from([1]), Buffer.from(signer.sign(msg)), msg]).toString("base64");
}

function client(extra = {}) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    calls.push(body);
    return new Response(JSON.stringify({ jsonrpc: "2.0", id: body.id, result: "ab".repeat(32) }), { status: 200 });
  };
  return { c: B.createJitoBlockEngineClient({ urls: [URL], fetchImpl, ourSigner: OURS.publicKey, ...extra }), calls };
}

async function refused(bundle, code, extra = {}, call = undefined) {
  const { c, calls } = client(extra);
  await assert.rejects(() => c.sendBundle(bundle, call), (err) => err instanceof B.LiveExecutionRefusal && err.code === code);
  assert.equal(calls.length, 0, `${code}: refused before any I/O`);
}

test("signers and writable accounts are read from legacy and v0 bytes", () => {
  for (const v0 of [false, true]) {
    const r = G.solanaTxSignersAndWritable(new Uint8Array(Buffer.from(tx(OURS, { v0 }), "base64")));
    assert.deepEqual([...r.signers], [OURS.publicKey]);
    assert.deepEqual([...r.writable].sort(), [OURS.publicKey, POOL].sort());
  }
  const unsigned = Buffer.from(tx(OURS), "base64");
  unsigned.fill(0, 1, 65);
  assert.equal(G.solanaTxSignersAndWritable(new Uint8Array(unsigned)), null, "empty signature is unreadable");
});

test("[ours, victim, ours] is refused before sendBundle (sandwich shape)", async () => {
  await refused([tx(OURS), tx(VICTIM), tx(OURS)], "BUNDLE_SANDWICH_SHAPE_REFUSED");
  await refused([tx(OURS), tx(VICTIM, { writable: FEED })], "BUNDLE_FOREIGN_TX_AFTER_OURS");
});

test("a bundle with no OURS leg is refused", async () => {
  await refused([tx(VICTIM)], "BUNDLE_HAS_NO_OURS_LEG");
});

test("two foreign legs are refused; an owner-allowlisted oracle leg does not count", async () => {
  await refused([tx(VICTIM), tx(OTHER), tx(OURS)], "BUNDLE_TOO_MANY_FOREIGN_LEGS");
  const { c, calls } = client({ foreignSignerAllowlist: [ORACLE.publicKey] });
  assert.equal((await c.sendBundle([tx(ORACLE, { writable: FEED }), tx(VICTIM), tx(OURS)])).status, "SENT");
  assert.equal(calls.length, 1);
});

test("an undecodable leg is refused", async () => {
  await refused(["AQID", tx(OURS)], "BUNDLE_SIGNER_UNRECOVERABLE");
});

test("no fee payer configured, or a per-call signer that disagrees, is refused", async () => {
  await refused([tx(OURS)], "BUNDLE_SIGNER_NOT_CONFIGURED", { ourSigner: null });
  await refused([tx(OURS)], "BUNDLE_SIGNER_MISMATCH", {}, { ourSigner: VICTIM.publicKey });
  assert.throws(() => B.createJitoBlockEngineClient({ urls: [URL], fetchImpl: async () => null, ourSigner: "nope" }), RangeError);
});

test("legitimate backrun [victim, ours] and single-leg [ours] still go out", async () => {
  const { c, calls } = client();
  const backrun = [tx(VICTIM), tx(OURS)];
  const sent = await c.sendBundle(backrun);
  assert.equal(sent.status, "SENT");
  assert.deepEqual(calls[0].params, [backrun, { encoding: "base64" }]);
  const { c: perCall, calls: perCallCalls } = client({ ourSigner: null });
  assert.equal((await perCall.sendBundle([tx(OURS, { v0: true })], { ourSigner: OURS.publicKey })).status, "SENT");
  assert.equal(perCallCalls.length, 1);
});

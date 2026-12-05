/**
 * W65 (lane-b): backrun-only bundle order for EVM bundles, read from the signed bytes (JS port of the Python I11 rule).
 * Throwaway keys only; offline; ethers (when present via APEX_ETHERS_MODULE or mev_bot/node_modules) cross-checks recovery.
 */
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import * as S from "../../evm_live_signer.mjs";
import * as G from "../../bundle_order_guard.mjs";
import { planFourBuilderBundleFanout, scoreBaseFlashblocksInclusion } from "../../flashblocks_timeboost_router.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
async function loadEthers() {
  for (const c of [process.env.APEX_ETHERS_MODULE, path.join(ROOT, "mev_bot", "node_modules", "ethers", "lib.esm", "index.js")].filter(Boolean)) {
    try {
      if (fs.existsSync(c)) return (await import(pathToFileURL(c).href)).ethers;
    } catch {
      // optional cross-check only
    }
  }
  return null;
}
const ethers = await loadEthers();

// throwaway test keys (never real)
const OURS = S.createSigner(`0x${"11".repeat(32)}`);
const VICTIM = S.createSigner(`0x${"22".repeat(32)}`);
const OTHER = S.createSigner(`0x${"33".repeat(32)}`);
const ORACLE = S.createSigner(`0x${"44".repeat(32)}`);
const POOL = `0x${"aa".repeat(20)}`;
const ROUTER = `0x${"bb".repeat(20)}`;
const FEED = `0x${"cc".repeat(20)}`;
const ENV = { KEEPER_LIVE_ARMED: "0" };

let nonce = 0n;
const tx = (signer, to = POOL, accessList = []) =>
  signer.signEip1559({ chainId: 1n, nonce: nonce++, maxPriorityFeePerGas: 1n, maxFeePerGas: 30n * 10n ** 9n, gasLimit: 300_000n, to, value: 0n, data: "0x", accessList }).rawTx;

const plan = (bundleTxs, extra = {}) =>
  planFourBuilderBundleFanout({
    expectedNetProfitWei: 10n ** 17n,
    estimatedGasUnits: 200_000n,
    opportunityKind: "atomic_arb",
    revmGateResult: { passed: true },
    bundleTxs,
    ourSignerAddress: OURS.address,
    env: ENV,
    ...extra,
  });

test("sender and touched set are recovered from the signed bytes", () => {
  const r = G.evmTxSenderAndTouched(tx(OURS, POOL, [{ address: ROUTER, storageKeys: [] }]));
  assert.equal(r.sender, OURS.address.toLowerCase());
  assert.deepEqual([...r.touched].sort(), [POOL, ROUTER].sort());
  for (const bad of ["0x02deadbeef", "0x", "not hex", `0x03${"00".repeat(80)}`, null]) {
    assert.equal(G.evmTxSenderAndTouched(bad).sender, null, String(bad));
  }
});

test("[ours, victim, ours] labelled atomic_arb is refused (sandwich shape), never planned", () => {
  const p = plan([tx(OURS), tx(VICTIM), tx(OURS)]);
  assert.equal(p.accepted, false);
  assert.ok(p.reasons.includes("BUNDLE_SANDWICH_SHAPE_REFUSED"), p.reasons.join());
  assert.equal(p.bundleOrderVerified, false);
  assert.deepEqual(p.selectedBuilders, []);
  // a foreign leg after ours on an unrelated contract is still refused
  assert.ok(plan([tx(OURS, POOL), tx(VICTIM, FEED)]).reasons.includes("BUNDLE_FOREIGN_TX_AFTER_OURS"));
  // the Base path carries the same byte-level gate
  const base = scoreBaseFlashblocksInclusion({
    expectedNetProfitWei: 10n ** 17n, estimatedGasUnits: 200_000n, revmGateResult: { passed: true },
    bundleTxs: [tx(OURS), tx(VICTIM), tx(OURS)], ourSignerAddress: OURS.address, env: ENV,
  });
  assert.equal(base.accepted, false);
  assert.ok(base.reasons.includes("BUNDLE_SANDWICH_SHAPE_REFUSED"));
});

test("a bundle with no OURS leg is refused", () => {
  const p = plan([tx(VICTIM)]);
  assert.equal(p.accepted, false);
  assert.ok(p.reasons.includes("BUNDLE_HAS_NO_OURS_LEG"), p.reasons.join());
});

test("two foreign legs are refused; an owner-allowlisted oracle leg does not count", () => {
  const two = plan([tx(VICTIM), tx(OTHER), tx(OURS)]);
  assert.equal(two.accepted, false);
  assert.ok(two.reasons.includes("BUNDLE_TOO_MANY_FOREIGN_LEGS"), two.reasons.join());
  const listed = plan([tx(ORACLE, FEED), tx(VICTIM), tx(OURS)], { foreignSignerAllowlist: [ORACLE.address] });
  assert.equal(listed.accepted, true, listed.reasons.join());
  assert.equal(listed.bundleOrderVerified, true);
  assert.throws(() => G.signerAllowlist(Array(33).fill(ORACLE.address), G.normalizeEvmAddress), { code: "FOREIGN_SIGNER_ALLOWLIST_INVALID" });
});

test("an undecodable leg is refused (signer unrecoverable)", () => {
  const p = plan(["0x02deadbeefdeadbeef", tx(OURS)]);
  assert.equal(p.accepted, false);
  assert.ok(p.reasons.includes("BUNDLE_SIGNER_UNRECOVERABLE"), p.reasons.join());
  // a tampered signature recovers a different (foreign) signer: never ours
  const good = tx(OURS);
  const tampered = `${good.slice(0, -2)}${good.slice(-2) === "01" ? "02" : "01"}`;
  assert.equal(plan([tampered]).accepted, false);
});

test("legitimate backrun [victim, ours] and single-leg [ours] still plan; label alone never proves order", () => {
  const backrun = plan([tx(VICTIM), tx(OURS), tx(OURS)]);
  assert.equal(backrun.accepted, true, backrun.reasons.join());
  assert.equal(backrun.bundleOrderVerified, true);
  assert.deepEqual(G.assertEvmBackrunBundle([tx(VICTIM), tx(OURS)], { ourAddress: OURS.address }), { OURS: 1, FOREIGN: 1, UNKNOWN: 0 });
  const single = plan([tx(OURS)]);
  assert.equal(single.accepted, true, single.reasons.join());
  assert.equal(single.bundleOrderVerified, true);
  assert.equal(plan(null).bundleOrderVerified, false, "no bytes: order is unverified, not proven by the label");
  assert.ok(plan([tx(OURS)], { ourSignerAddress: "nope" }).reasons.includes("EVM_SIGNER_INVALID"));
  assert.ok(plan([tx(OURS)], { opportunityKind: "sandwich" }).reasons.includes("SANDWICH_OR_FORBIDDEN_EDGE_BLOCKED"));
});

test("ethers cross-check: legacy EIP-155, type-1 and type-2 senders recover identically", { skip: ethers ? false : "ethers not installed" }, async () => {
  const w = new ethers.Wallet(`0x${"55".repeat(32)}`);
  const base = { to: POOL, nonce: 1, gasLimit: 21_000, value: 0n, chainId: 1 };
  for (const extra of [{ type: 0, gasPrice: 10n }, { type: 1, gasPrice: 10n, accessList: [{ address: ROUTER, storageKeys: [] }] },
    { type: 2, maxFeePerGas: 10n, maxPriorityFeePerGas: 1n }]) {
    const raw = await w.signTransaction({ ...base, ...extra });
    assert.equal(G.evmTxSenderAndTouched(raw).sender, w.address.toLowerCase(), `type ${extra.type}`);
    assert.equal(ethers.Transaction.from(raw).from.toLowerCase(), w.address.toLowerCase());
  }
});

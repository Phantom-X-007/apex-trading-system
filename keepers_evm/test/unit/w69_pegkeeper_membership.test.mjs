/**
 * W69 round 2 (PR #776 review): the shared PegKeeper row validator (evm_live_signer.parsePegKeeperPools) and the armed
 * startup membership proof (keeper_runner.verifyPegKeeperMembership), unit level. Offline fake read clients.
 */
import assert from "node:assert/strict";
import test from "node:test";

import { LiveSignerError, PEGKEEPER_MAX_ROWS, parsePegKeeperPools } from "../../evm_live_signer.mjs";
import { CRVUSD_MAINNET, verifyPegKeeperMembership } from "../../keeper_runner.mjs";
import { SIGNER_HEAD_BATCH, aggregate3WordsReturn } from "./live_harness.mjs";
import { CRVUSD, PK_FACTORY, PK_POLICY, PK_SELECTORS, answerPegKeeperMembership, lpTokenFor } from "./pegkeeper_membership_fixture.mjs";

const PK1 = "0x1111111111111111111111111111111111111111";
const PK2 = "0x2222222222222222222222222222222222222222";
const row = (address, extra = {}) => ({ address, lpTokenAddress: lpTokenFor(address), ...extra });
const HEAD = 21_000_000n;
const word = (v) => `0x${BigInt(v).toString(16).padStart(64, "0")}`;

/** A fake chain-verified read client. `override({ to, data })` may answer first: a string result, or an Error to throw. */
function fakeProbe({ listed = [row(PK1)], override = () => null, delayMs = 0, log = [] } = {}) {
  return {
    provider: "fake",
    async call(method, params) {
      if (delayMs) await new Promise((r) => setTimeout(r, delayMs));
      const [tx, tag] = params;
      log.push({ method, to: String(tx.to).toLowerCase(), data: String(tx.data).toLowerCase(), tag });
      const o = override({ to: String(tx.to).toLowerCase(), data: String(tx.data).toLowerCase() });
      if (o instanceof Error) throw o;
      if (o !== null && o !== undefined) return o;
      if (String(tx.data).toLowerCase() === SIGNER_HEAD_BATCH) return aggregate3WordsReturn([1n, HEAD, 0xabcdefn]);
      const a = answerPegKeeperMembership(tx, listed);
      if (a) return a;
      throw new Error("execution reverted");
    },
  };
}

test("parsePegKeeperPools: accepts the documented forms and normalises addresses to lowercase", () => {
  assert.deepEqual(parsePegKeeperPools(""), []);
  assert.deepEqual(parsePegKeeperPools("[]"), []);
  const out = parsePegKeeperPools(JSON.stringify([
    { address: PK1.toUpperCase().replace("0X", "0x"), lpTokenAddress: lpTokenFor(PK1) },
    { id: "pk-b", label: "frxUSD", address: PK2, lpTokenAddress: lpTokenFor(PK2), decimals: 18, rewardTokenPriceUsd: "2", actionDelayS: 900 },
  ]));
  assert.equal(out[0].address, PK1);
  assert.equal(out[1].rewardTokenPriceUsd, "2", "other fields kept as given");
  assert.doesNotThrow(() => parsePegKeeperPools([row(PK1, { rewardTokenPriceUsd: 1, actionDelayS: "900" })]), "numeric price / string delay");
  assert.doesNotThrow(() => parsePegKeeperPools([row(PK1, { rewardTokenPriceUsd: "0.000000000000000001" })]), "the smallest positive price");
});

test("parsePegKeeperPools: errors carry the caller's code and never skip a row; size is bounded", () => {
  assert.throws(() => parsePegKeeperPools("{nope"), (e) => e instanceof LiveSignerError && e.code === "CONFIG_INVALID");
  assert.throws(() => parsePegKeeperPools('{"address":"0x1"}'), /must be a JSON array/);
  assert.throws(() => parsePegKeeperPools([null], { code: "CALL_POLICY_INVALID" }), (e) => e.code === "CALL_POLICY_INVALID" && /row 0: must be a plain object/.test(e.message));
  assert.throws(() => parsePegKeeperPools([row(PK1), { address: PK2 }]), /row 1: lpTokenAddress is required/);
  assert.throws(() => parsePegKeeperPools([row(PK1, { id: "bad id with spaces" })]), /id must match/);
  assert.throws(() => parsePegKeeperPools([row(PK1, { actionDelayS: 10_000_000 })]), /actionDelayS/);
  const many = Array.from({ length: PEGKEEPER_MAX_ROWS + 1 }, (_, i) => row(`0x${(0x1000 + i).toString(16).padStart(40, "0")}`));
  assert.throws(() => parsePegKeeperPools(many), /max 64/);
});

test("verifyPegKeeperMembership: listed rows with matching pool() pass on every client; every read is pinned to that client's head", async () => {
  const logs = [[], []];
  const probes = logs.map((log) => fakeProbe({ listed: [row(PK1), row(PK2)], log }));
  assert.deepEqual(await verifyPegKeeperMembership({ pools: [row(PK2), row(PK1)], probes }), { verified: 2, clients: 2 });
  for (const log of logs) {
    const reads = log.filter((l) => l.data !== SIGNER_HEAD_BATCH);
    assert.ok(reads.length > 0);
    assert.ok(reads.every((l) => l.tag === `0x${HEAD.toString(16)}`), "pinned to the head block");
  }
  assert.equal(CRVUSD_MAINNET, CRVUSD);
  assert.deepEqual(await verifyPegKeeperMembership({ pools: [], probes: [] }), { verified: 0, clients: 0 }, "no rows: nothing to prove");
});

test("verifyPegKeeperMembership: every way the proof can fail refuses PEGKEEPER_NOT_VERIFIED", async () => {
  const pools = [row(PK1)];
  const refuse = async (probes, re, what) => {
    await assert.rejects(verifyPegKeeperMembership({ pools, probes }), (e) => e instanceof LiveSignerError && e.code === "PEGKEEPER_NOT_VERIFIED" && re.test(e.message), what);
  };
  await refuse([], /no chain-1 read client/, "no read client");
  await refuse([fakeProbe({ listed: [row(PK2)] })], /is not a crvUSD monetary policy PegKeeper/, "not listed");
  await refuse([fakeProbe({ listed: [row(PK1, { lpTokenAddress: lpTokenFor(PK2) })] })], /pool\(\) of .* is not its lpTokenAddress/, "pool() mismatch");
  await refuse([fakeProbe(), fakeProbe({ listed: [] })], /read client 1: .*not a crvUSD monetary policy PegKeeper/, "second client disagrees");
  await refuse([fakeProbe({ override: ({ to }) => (to === CRVUSD ? new Error("503") : null) })], /crvUSD.minter\(\) unreadable/, "minter unreadable");
  await refuse([fakeProbe({ override: ({ to, data }) => (to === PK_FACTORY && data === PK_SELECTORS.stablecoin ? word(PK2) : null) })], /stablecoin\(\) is not crvUSD/, "factory of another stablecoin");
  await refuse([fakeProbe({ override: ({ to, data }) => (to === PK_FACTORY && data === PK_SELECTORS.nCollaterals ? word(0) : null) })], /n_collaterals\(\) = 0/, "no controllers");
  await refuse([fakeProbe({ override: ({ to, data }) => (to === PK_FACTORY && data === PK_SELECTORS.nCollaterals ? word(10_000) : null) })], /n_collaterals\(\) = 10000/, "absurd controller count");
  await refuse([fakeProbe({ override: ({ data }) => (data === PK_SELECTORS.pool ? "0x" : null) })], /pool\(\) of .* answered no word/, "pool() empty");
  await refuse([fakeProbe({ override: ({ data }) => (data === SIGNER_HEAD_BATCH ? new Error("down") : null) })], /read client 0: head unreadable/, "head unreadable");
  // a peg_keepers(i) error only shortens the list: a PegKeeper listed after it is never accepted
  const listedAfterRevert = fakeProbe({ listed: [row(PK2), row(PK1)], override: ({ to, data }) => (to === PK_POLICY && data === `${PK_SELECTORS.pegKeepers}${"0".repeat(64)}` ? new Error("reverted") : null) });
  await refuse([listedAfterRevert], /not a crvUSD monetary policy PegKeeper/, "list cut by an error");
});

test("verifyPegKeeperMembership latency: ~6 sequential round trips per client, clients in parallel (one-time armed startup cost)", async () => {
  const RTT = 40;
  const probes = [fakeProbe({ delayMs: RTT, listed: [row(PK1), row(PK2)] }), fakeProbe({ delayMs: RTT, listed: [row(PK1), row(PK2)] })];
  const t0 = Date.now();
  await verifyPegKeeperMembership({ pools: [row(PK1), row(PK2)], probes });
  const ms = Date.now() - t0;
  // head, minter, stablecoin+n_collaterals, controllers, monetary_policy, peg_keepers(0..7): 6 RTTs (pool() overlaps)
  assert.ok(ms >= 5 * RTT && ms < 10 * RTT, `${ms} ms at ${RTT} ms per round trip`);
});

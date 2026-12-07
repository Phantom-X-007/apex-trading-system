/**
 * W68 head plausibility, review r2 of fdffe8d8 (Gemini, cross-vendor: REQUEST_CHANGES). An HTTP `Date` header is
 * untrusted input from a possibly hostile endpoint: it may only ever REFUSE more than e45980b2 did, or help an honest
 * head together with the head's own endpoint AND an independent provider. Each test below is one of the reviewer's
 * repros (scripts/repro_attacks.mjs, verify_fixes_and_oracle.mjs) ported onto in-process fixtures
 * (head_date_adversary_repros.mjs): each failed at fdffe8d8 and holds at e45980b2. No network, no keys of value, no real
 * time; the armed keeper cycle (1B) signs with throwaway keys into a fixture relay.
 */
import assert from "node:assert/strict";
import test from "node:test";

import * as R from "../../evm_rpc.mjs";
import * as KR from "../../keeper_runner.mjs";
import * as PK from "../../pegkeeper_v2.mjs";
import * as S from "../../evm_live_signer.mjs";
import * as X from "./head_date_adversary_repros.mjs";

test("1A cold start: a BACKUP's low-numbered fork with a Date 35 s slow never demotes two honest Date-sending providers (fdffe8d8: fork served 20/20 cycles)", async () => {
  const r = await X.repro1A(R);
  assert.equal(r.forkAdmitted, 0);
  assert.equal(r.honestAdmitted, 20, "the honest head is served every cycle");
});

test("1B armed keeper cycle: a backup scan RPC's fork priced at $200/ETH never reaches the relay; the plan is priced on the honest chain (fdffe8d8: a live money-losing bundle was broadcast)", async () => {
  const r = await X.repro1B({ R, KR, PK, S });
  assert.equal(r.scanBlockHash, "honest");
  assert.equal(r.ethUsdRead, "3000");
  assert.equal(r.bundlesSent, 0);
  assert.equal(r.broadcast, 0);
});

test("1C PC clock 8 s slow, the backup's forged Date within FUTURE_SKEW_S of the wall clock: the honest head is chosen and admitted, never the fork (fdffe8d8: block 100 admitted)", async () => {
  const r = await X.repro1C(R);
  assert.equal(r.block, 22_000_000);
  assert.equal(r.staleReason, null);
  assert.equal(r.forkAdmitted, false);
});

test("1D warm keeper: a primary turning hostile (fork + slow Date) neither wedges the honest backup past the deadman (fdffe8d8: 45/45 HEAD_REGRESSED) nor wins the cold start after a restart", async () => {
  const r = await X.repro1D(R);
  assert.equal(r.forkAdmitted, 0);
  assert.ok(r.anchorBlocked <= 1, `anchor-only refusals ${r.anchorBlocked} (e45980b2: 1, the switch-over cycle)`);
  assert.ok(r.refused <= 1, `refused cycles ${r.refused}`);
  assert.equal(r.afterRestart.forkAdmitted, false);
  assert.equal(r.afterRestart.staleReason, null);
  assert.ok(r.afterRestart.block >= 22_000_000);
});

test("2A a regressed SECONDARY's Date (= this PC's slow wall clock) never vouches for a Date-less primary stuck 36 s / 48 s back (fdffe8d8: both admitted)", async () => {
  const r = await X.repro2A(R);
  assert.equal(r.age36, "STALE_HEAD");
  assert.equal(r.age48, "STALE_HEAD");
});

test("2B a secondary's Date = ts - 15 neither admits a 28 s-old head over the provisional anchor nor re-anchors 28 s behind real time; the 42 s-old head stays refused (fdffe8d8: anchor -28 s, 42 s head admitted)", async () => {
  const r = await X.repro2B(R);
  assert.equal(r.step2, "STALE_HEAD");
  assert.ok(r.anchorBehindRealS === null || r.anchorBehindRealS >= 0, `anchor ${r.anchorBehindRealS} s vs real time`);
});

test("2C a scan refused by the caller's earlier clock (FUTURE_BLOCK_TIMESTAMP) still attests its head but never removes evidence: the provisional floor and anchor stay (fdffe8d8: floor 22000003 -> 22000001)", async () => {
  const r = await X.repro2C(R);
  assert.equal(r.s1, "FUTURE_BLOCK_TIMESTAMP");
  assert.equal(r.floorBefore, 22_000_003);
  assert.equal(r.floorAfter, 22_000_003);
  assert.equal(r.anchorKept, true);
});

test("minBlockTimeS override probe: 12 s on Base (above the table's 2 s) is refused; the honest lagging pair stays HEAD_REGRESSED as with the table bound (fdffe8d8: the 10-block-regressed head was admitted)", async () => {
  const over = await X.reproMinBlockTimeOverride(R, 12);
  assert.equal(over.rejected, true);
  assert.match(over.error, /exceeds chain 8453's 2 s bound/);
  const table = await X.reproMinBlockTimeOverride(R, null);
  assert.equal(table.staleReason, "HEAD_REGRESSED");
  assert.equal(table.lagAdmitted, false);
});

test("minBlockTimeS override on a client bound to no chain at construction: clamped to the chain's table bound when the scan opens (never larger)", async () => {
  // same probe through a client built without expectedChainId: the override cannot be refused up front, so open()
  // clamps it to Base's 2 s and the lagging pair is refused exactly as with the table bound
  const H = "https://mainnet.base.org/K1";
  const L1 = "https://rpc.ankr.com/base/K2";
  const L2 = "https://base.llamarpc.com/K3";
  const w = { utc: X.T0, skewS: -20, mono: 0 };
  let cycle = 0;
  const clientFactory = X.simClientFactory(R, 8453, (url) => {
    if (cycle === 0) return url === H ? { number: 30_000_010, timestamp: X.T0, httpDateS: null, tag: "fresh" } : { error: "HTTP 503" };
    if (url === H) return { error: "HTTP 503" };
    return { number: 30_000_000, timestamp: X.T0 - 20, httpDateS: null, tag: "lag-10" };
  });
  const health = new Map();
  const mk = () => R.makeFailoverEvmRpc([H, L1, L2], { clientFactory, health, retries: 0, minBlockTimeS: 12, now: () => (w.utc + w.skewS) * 1000, monotonicNow: () => w.mono });
  await R.openScan(mk(), { expectedChainId: 8453 });
  cycle = 1;
  w.utc = X.T0 + 5;
  w.mono = 5000;
  const s1 = await R.openScan(mk(), { expectedChainId: 8453 });
  assert.equal(s1.staleReason, "HEAD_REGRESSED");
});

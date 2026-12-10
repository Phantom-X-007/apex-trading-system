// #847 r3 pre-review by Claude (same vendor as the author; not the required outside review), lane-b. Offline only.
// Finding: the Morpho pre-liquidation watcher's ARMED Borrow-log discovery (collectMorpho, quorum: true) read every
// window on the RPC's raw providers (every configured one, a provider below the pin included) through quorumBorrowLogs
// with no pin witnesses, and quorumBorrowLogs counted a provider without witnesses as pin-confirmed. So a provider
// that does not have the pinned block — an HONEST one a block behind, or one on another branch — vetoed the window
// (DISCOVERY_BEHIND) with its error answer or its own logs, every cycle it lagged. The answer rule: a failed pin
// confirmation is NO ANSWER (absent); >= 2 distinct confirmed providers must agree.
// Fix: ONE builder of the pinned log readers (morpho_borrower_indexer pinWitnessedLogReaders, used by the index, the
// Morpho Blue scanner and this watcher); quorumBorrowLogs requires both witnesses (a provider without them is absent).
// Every third provider below is behind the production transport (makeFailoverRpc + makeRpc over a fixture fetch).
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as W from "../../morpho_preliq_watcher.mjs";
import { pinWitnessedLogReaders, quorumBorrowLogs } from "../../morpho_borrower_indexer.mjs";
import { makeFailoverRpc, toQuantity } from "../../rpc_and_safety.mjs";
import { FIXTURE_MARKET, armedScanFixture } from "./armed_morpho_fixture.mjs";
import { headHashOf } from "../../../keepers_evm/test/unit/live_harness.mjs";

const N = 24_000_000n; // the fixture's head (armedScanFixture default)
const NOW_MS = 1_800_000_000_000;
const TS = BigInt(Math.floor(NOW_MS / 1000));
const json = (status, body) => new Response(typeof body === "string" ? body : JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const callsIn = (params) => {
  const d = String(params?.[0]?.data ?? "");
  return d.length >= 138 ? Number(BigInt(`0x${d.slice(74, 138)}`)) : -1;
};
const tmp = [];
after(() => tmp.forEach((d) => fs.rmSync(d, { recursive: true, force: true })));

/**
 * One armed pre-liquidation cycle (discovery on, 100 blocks) over the fixture's two honest providers (they answer
 * eth_getLogs with no Borrow log) plus a third provider on the production transport whose behaviour `third` sets:
 *   head: "pin" (same head) | "lag" (one block behind the pin, its own hash);
 *   pin:  "confirm" (answers every pinned eth_call honestly) | "refuse" ("header not found" on every pinned eth_call);
 *   logs: "honest" | "error" (JSON-RPC error, HTTP `status`) | "forge" (one extra Borrow log) | "beyond" (error past its head).
 */
async function cycle(third, { status = 200 } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-prerev-847-"));
  tmp.push(dir);
  const fx = armedScanFixture(dir);
  fx.env.MORPHO_DISCOVERY_BLOCKS = "100";
  const cfg = W.morphoConfigFromEnv(fx.env);
  const base = fx.rpcFor("morpho", cfg);
  const withLogs = (p) => ({ provider: p.provider, call: (m, ps, o) => (m === "eth_getLogs" ? Promise.resolve([]) : p.call(m, ps, o)) });
  const honest = base.providers[0];
  const asked = { logs: 0, confirms: 0 };
  const fetchImpl = async (_u, init) => {
    const { id, method, params } = JSON.parse(init.body);
    const ok = (result) => json(200, { jsonrpc: "2.0", id, result });
    const err = (s, error) => json(s, { jsonrpc: "2.0", id, error });
    if (method === "eth_chainId") return ok("0x1");
    if (method === "eth_getBlockByNumber" && third.head === "lag") {
      return ok({ number: toQuantity(N - 1n), hash: headHashOf(N - 1n), timestamp: toQuantity(TS - 12n), baseFeePerGas: toQuantity(10n ** 10n) });
    }
    if (method === "eth_getLogs") {
      asked.logs++;
      if (third.logs === "error") return err(status, { code: -32010, message: "fixture provider diagnostic" });
      if (third.logs === "beyond") return err(200, { code: -32000, message: "block range extends beyond current head block" });
      if (third.logs === "forge") {
        return ok([{ address: cfg.morpho, blockNumber: params[0].toBlock, topics: [`0x${"11".repeat(32)}`, FIXTURE_MARKET, `0x${"00".repeat(12)}${"77".repeat(20)}`, `0x${"00".repeat(12)}${"77".repeat(20)}`], data: "0x" }]);
      }
      return ok([]);
    }
    if (method === "eth_call" && typeof params?.[1] === "object") {
      if (callsIn(params) === 4) asked.confirms++;
      if (third.pin === "refuse") return err(200, { code: -32000, message: "header not found" });
    }
    return ok(await honest.call(method, params));
  };
  const p3 = makeFailoverRpc(["https://m3.live.invalid"], { expectChainId: 1, retries: 0, fetchImpl }).providers[0];
  const rpc = { call: (m, p) => base.call(m, p), providers: [withLogs(base.providers[0]), withLogs(base.providers[1]), p3] };
  const r = await W.scanMorpho({ cfg, rpc, nowMs: NOW_MS, quorum: true, cycle: 1, morphoState: W.createMorphoScanState() });
  const s = r.summary ?? {};
  return { status: r.status, errors: (s.discoveryErrors ?? []).map((e) => e.code), complete: (s.discoveryCoverage ?? []).map((c) => c.complete), asked };
}

describe("#847 r3 pre-review: the pre-liquidation watcher's armed Borrow-log discovery counts only pin-confirmed scan providers", () => {
  it("baseline: three honest providers at the pin -> discovery complete, no error", async () => {
    const r = await cycle({ head: "pin", pin: "confirm", logs: "honest" });
    assert.equal(r.status, "OK");
    assert.deepEqual(r.errors, []);
    assert.deepEqual(r.complete, [true]);
  });
  it("an HONEST provider one block behind the pin (an error past its head) is absent: discovery complete (was DISCOVERY_BEHIND)", async () => {
    const r = await cycle({ head: "lag", pin: "confirm", logs: "beyond" });
    assert.deepEqual(r.errors, [], JSON.stringify(r));
    assert.deepEqual(r.complete, [true]);
    assert.equal(r.asked.logs, 0, "a provider below the pin is not one of the pin's scan providers: never asked");
  });
  it("a provider that fails its pin confirmation and answers with a JSON-RPC error is absent: discovery complete (was DISCOVERY_BEHIND)", async () => {
    for (const status of [200, 503]) {
      const r = await cycle({ head: "pin", pin: "refuse", logs: "error" }, { status });
      assert.deepEqual(r.errors, [], `HTTP ${status}: ${JSON.stringify(r)}`);
      assert.deepEqual(r.complete, [true]);
    }
  });
  it("a provider that fails its pin confirmation and forges a Borrow log is absent: discovery complete (was DISCOVERY_BEHIND)", async () => {
    const r = await cycle({ head: "pin", pin: "refuse", logs: "forge" });
    assert.deepEqual(r.errors, [], JSON.stringify(r));
    assert.deepEqual(r.complete, [true]);
  });
  it("control: a pin-CONFIRMED provider's JSON-RPC error answer (HTTP 200 / 400 / 429 / 503) still holds the window", async () => {
    for (const status of [200, 400, 429, 503]) {
      const r = await cycle({ head: "pin", pin: "confirm", logs: "error" }, { status });
      assert.deepEqual(r.errors, ["DISCOVERY_BEHIND"], `HTTP ${status}: ${JSON.stringify(r)}`);
      assert.deepEqual(r.complete, [false]);
      assert.ok(r.asked.confirms >= 2, "its pin was confirmed before and after its logs");
    }
  });
  it("control: a pin-CONFIRMED forger still holds the window (two agreeing providers never outvote it)", async () => {
    const r = await cycle({ head: "pin", pin: "confirm", logs: "forge" });
    assert.deepEqual(r.errors, ["DISCOVERY_BEHIND"]);
    assert.deepEqual(r.complete, [false]);
  });
});

describe("#847 r3 pre-review: quorumBorrowLogs has no witness-less mode; pinWitnessedLogReaders is the one builder", () => {
  const parse = (raw) => new Map([[1n, new Set(raw)]]);
  it("two agreeing providers WITHOUT pin witnesses are absent (was: counted as confirmed)", async () => {
    const ps = [0, 1].map((i) => ({ provider: `p${i}.invalid`, call: async () => ["a"] }));
    await assert.rejects(quorumBorrowLogs(ps, {}, parse), (e) => e.code === "DISCOVERY_BEHIND");
    const half = [0, 1].map((i) => ({ provider: `p${i}.invalid`, call: async () => ["a"], pinned: async () => true }));
    await assert.rejects(quorumBorrowLogs(half, {}, parse), (e) => e.code === "DISCOVERY_BEHIND", "pinned alone (no reconfirm) is not a confirmation");
  });
  it("the builder: one `pinned` per reader set, a fresh `reconfirm` per read, scan providers only; refuses a quorum without confirmPin", async () => {
    let confirms = 0;
    const scan = [0, 1].map((i) => ({ provider: `p${i}.invalid`, call: async () => ["a"] }));
    const readers = pinWitnessedLogReaders(scan, async () => { confirms++; return true; });
    assert.deepEqual(await quorumBorrowLogs(readers, {}, parse), new Map([[1n, new Set(["a"])]]));
    assert.equal(confirms, 4, "2 providers x (pinned + reconfirm)");
    await quorumBorrowLogs(readers, {}, parse);
    assert.equal(confirms, 6, "pinned is cached per reader set; reconfirm is asked again");
    assert.throws(() => pinWitnessedLogReaders(scan, null), (e) => e.code === "INVALID_INPUT");
  });
  it("discovery with `quorum: true` (the raw-providers mode) is refused per window: INVALID_INPUT, nothing read", async () => {
    let reads = 0;
    const rpc = { providers: [0, 1].map((i) => ({ provider: `p${i}.invalid`, call: async () => { reads++; return []; } })) };
    const d = await W.discoverMarketBorrowersBounded({ rpc, morpho: `0x${"b1".repeat(20)}`, marketId: FIXTURE_MARKET, headNumber: N, maxBlocks: 100, quorum: true });
    assert.equal(d.error?.code, "INVALID_INPUT", JSON.stringify(d.error));
    assert.equal(reads, 0);
  });
});

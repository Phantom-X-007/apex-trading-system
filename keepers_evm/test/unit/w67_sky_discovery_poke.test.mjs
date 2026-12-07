// W67 (R-027 Sky part, R-072 fix 3): runner-side Clipper auction discovery bounded by the signer's own allowlist, and
// Spotter.poke -> Dog.bark in one Multicall3 tx. Mocked RPC only; no network; nothing is signed.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { MULTICALL3_ADDRESS, RAD, RAY, WAD, ZERO_ADDRESS, encodeAggregate3, encodeCall, padAddress, padBool, padUint256 } from "../../evm_rpc.mjs";
import { SKY_SELECTORS, decodeUint256Array, discoverClipperAuctions, discoverSkyAuctions, encodeDogBark, encodeSkyPokeBark, encodeSpotterPoke, resolveIlkBytes32, scanSkyBarkRedo } from "../../sky_bark_redo.mjs";
import { applySkyPokeBark, loadRunnerConfig, runKeeperCycle, skyConfiguredClippers } from "../../keeper_runner.mjs";
import { buildKeeperLivePlans, keeperLiveSpec } from "../../keeper_live_plans.mjs";
import { POLICY_SELECTORS, buildEvmCallPolicy, callPolicyProblem, decodeMulticall3Aggregate3, openEvmLiveSession, resolveLiveArming } from "../../evm_live_signer.mjs";
import { encodeClipperTake } from "../../executor_v3_encoder.mjs";
import { armedEnv, createMockEvm, writeKeyFile } from "./live_harness.mjs";

const DOG = "0x1111111111111111111111111111111111111111";
const VAT = "0x2222222222222222222222222222222222222222";
const SPOT = "0x3333333333333333333333333333333333333333";
const C1 = "0x4444444444444444444444444444444444444444"; // configured clipper
const C2 = "0x5555555555555555555555555555555555555555"; // on-chain clipper the owner never configured
const URN = "0x6666666666666666666666666666666666666666";
const KPR = "0x7777777777777777777777777777777777777777";
const MC = MULTICALL3_ADDRESS.toLowerCase();
const ILK_A = resolveIlkBytes32("ETH-A");
const ILK_B = resolveIlkBytes32("WBTC-A");
const w = (...words) => `0x${words.join("")}`;
const ok = (returnData) => ({ success: true, returnData });

function aggregate3Output(results) {
  const tuples = results.map((r) => {
    const body = r.returnData.slice(2);
    const padded = body.padEnd(Math.ceil(body.length / 64) * 64, "0");
    return padBool(r.success) + padUint256(64n) + padUint256(BigInt(body.length / 2)) + padded;
  });
  let off = BigInt(results.length * 32);
  const heads = tuples.map((t) => {
    const h = padUint256(off);
    off += BigInt(t.length / 2);
    return h;
  });
  return w(padUint256(32n), padUint256(BigInt(results.length)), ...heads, ...tuples);
}

function uintArray(ids) {
  return w(padUint256(32n), padUint256(BigInt(ids.length)), ...ids.map((i) => padUint256(i)));
}

/** A recording mock with on-chain-like sequencing: a Spotter.poke earlier in the same multicall changes Vat.ilks spot. */
function mockRpc({ storedSpot = 2_100n * RAY, pokedSpot = 1_700n * RAY, listIds = { [C1]: [1n, 5n, 9n] }, dogClip = { [ILK_A]: C1, [ILK_B]: C2 } } = {}) {
  const log = [];
  const answer = (c, poked) => {
    const to = c.target.toLowerCase();
    const sel = c.callData.slice(0, 10);
    const arg = `0x${c.callData.slice(10, 74)}`;
    if (to === DOG && sel === SKY_SELECTORS.dogHole) return ok(w(padUint256(10_000_000n * RAD)));
    if (to === DOG && sel === SKY_SELECTORS.dogDirt) return ok(w(padUint256(0n)));
    if (to === DOG && sel === SKY_SELECTORS.dogIlks) return dogClip[arg] ? ok(w(padAddress(dogClip[arg]), padUint256(113n * 10n ** 16n), padUint256(5_000_000n * RAD), padUint256(0n))) : ok(w(padUint256(0n), padUint256(0n), padUint256(0n), padUint256(0n)));
    if (to === VAT && sel === SKY_SELECTORS.vatIlks) return ok(w(padUint256(0n), padUint256(RAY), padUint256(poked ? pokedSpot : storedSpot), padUint256(0n), padUint256(0n)));
    if (to === VAT && sel === SKY_SELECTORS.vatUrns) return ok(w(padUint256(10n * WAD), padUint256(20_000n * WAD)));
    if (to === SPOT && sel === SKY_SELECTORS.spotterPoke) return ok("0x");
    if (sel === SKY_SELECTORS.clipperTip) return ok(w(padUint256(10n * RAD)));
    if (sel === SKY_SELECTORS.clipperChip) return ok(w(padUint256(10n ** 15n)));
    return { success: false, returnData: "0x" };
  };
  return {
    log,
    verifyChainId: async () => 1n,
    eth_getBlockByNumber: async () => ({ number: 100n, timestamp: 1_700_000_000n, baseFeePerGas: 5_000_000_000n, hash: `0x${"ab".repeat(32)}` }),
    eth_gasPrice: async () => 5_000_000_000n,
    eth_estimateGas: async (tx) => (log.push({ m: "estimateGas", to: tx.to, data: tx.data }), 300_000n),
    multicall3: async (calls) => {
      log.push({ m: "multicall3", calls: calls.map((c) => ({ to: c.target.toLowerCase(), data: c.callData })) });
      let poked = false;
      return calls.map((c) => {
        if (c.callData.startsWith(SKY_SELECTORS.spotterPoke)) poked = true;
        return answer(c, poked);
      });
    },
    eth_call: async (tx) => {
      log.push({ m: "eth_call", to: tx.to.toLowerCase(), data: tx.data });
      const to = tx.to.toLowerCase();
      if (tx.data === SKY_SELECTORS.clipperList) {
        if (!listIds[to]) throw new Error("unexpected Clipper.list target");
        return uintArray(listIds[to]);
      }
      if (to === MC) return aggregate3Output([ok("0x"), ok(w(padUint256(42n)))]);
      if (to === DOG) throw Object.assign(new Error("execution reverted"), { data: "0x" }); // Dog/not-unsafe on the stored spot
      throw new Error(`unexpected eth_call to ${to}`);
    },
  };
}

const touched = (log, addr) => log.some((e) => e.to === addr || (e.calls ?? []).some((c) => c.to === addr));

test("discovery runs on the runner cycle: Clipper.list() on configured clippers feeds the redo scan", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w67-sky-"));
  try {
    const cfg = loadRunnerConfig({
      KEEPER_LIVE_ARMED: "0",
      KEEPER_STATE_DIR: dir,
      KEEPER_ALLOW_STATIC_ETH_PRICE: "1",
      KEEPER_ETH_PRICE_USD: "3000",
      KEEPER_SKY_DOG_ADDRESS: DOG,
      KEEPER_SKY_ILKS: "ETH-A,WBTC-A",
      KEEPER_SKY_AUCTIONS_JSON: JSON.stringify([{ ilk: "ETH-A", clipper: C1, auctionId: "1" }]),
    });
    assert.deepEqual([...cfg.sky.clippers.keys()], [C1]);
    const rpc = mockRpc();
    const out = await runKeeperCycle({ config: cfg, ethRpc: rpc, now: () => 1_700_000_000_000 });
    const sky = out.keepers.sky_bark_redo;
    assert.equal(sky.status, "ok");
    assert.deepEqual(sky.discovery, { ok: true, clippersListed: 1, discovered: 3, truncated: false, notConfigured: 1, errors: 0 });
    assert.ok(rpc.log.some((e) => e.m === "eth_call" && e.to === C1 && e.data === SKY_SELECTORS.clipperList), "Clipper.list() read this cycle");
    // configured auction 1 + discovered 1, 5, 9 -> deduped to 1, 5, 9, all on the configured clipper
    assert.equal(sky.scannedAuctions, 3);
    assert.deepEqual(sky.opportunities.map((o) => `${o.clipperAddress}:${o.auctionId}`), [`${C1}:1`, `${C1}:5`, `${C1}:9`]);
    const events = fs.readFileSync(cfg.eventsPath, "utf8");
    assert.match(events, /sky_clipper_not_configured/);
    assert.ok(events.includes(C2));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("a clipper discovered on chain but outside the owner's config is never listed, scanned or planned", async () => {
  const rpc = mockRpc({ listIds: { [C1]: [3n], [C2]: [77n] } });
  const d = await discoverSkyAuctions(rpc, { dogAddress: DOG, ilks: ["ETH-A", "WBTC-A"], configuredClippers: new Map([[C1, null]]) });
  assert.deepEqual(d.skipped, [{ ilk: "WBTC-A", clipper: C2, reason: "CLIPPER_NOT_CONFIGURED" }]);
  assert.deepEqual(d.auctions.map((a) => [a.clipper, a.auctionId, a.ilkLabel]), [[C1, 3n, "ETH-A"]]);
  assert.ok(!rpc.log.some((e) => e.m === "eth_call" && e.to === C2), "no Clipper.list() on an unconfigured clipper");

  const res = await scanSkyBarkRedo({ rpc, dogAddress: DOG, vatAddress: VAT, keeperAddress: KPR, auctions: d.auctions, ethPriceUsdWad: 3000n * WAD });
  const { plans } = buildKeeperLivePlans({ keepers: { sky_bark_redo: res }, ethPriceUsdWad: 3000n * WAD, beneficiary: KPR });
  assert.ok(!plans.some((p) => p.to === C2), "no plan targets the unconfigured clipper");
  assert.ok(!touched(rpc.log, C2), "no read of any kind on the unconfigured clipper");
  assert.ok(res.opportunities.every((o) => o.clipperAddress === C1));

  // the configured set is exactly the signer's Clipper.redo allowlist (#632 parity); discovery never adds to it
  const env = {
    KEEPER_SKY_AUCTIONS_JSON: JSON.stringify([{ ilk: "ETH-A", clipper: C1, auctionId: "1" }]),
    KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ to: SPOT, selector: POLICY_SELECTORS.clipperRedo, maxValueWei: "0" }, { to: URN, selector: "0x12345678", maxValueWei: "0" }]),
  };
  const set = skyConfiguredClippers(env);
  assert.deepEqual([...set.keys()].sort(), [C1, SPOT].sort());
  assert.equal(set.get(C1), "ETH-A");
  const policy = buildEvmCallPolicy({ config: { prefix: "KEEPER", chains: new Map([[1, { chainId: 1 }]]) }, env });
  const redo = (to) => callPolicyProblem(policy, { chainId: 1, to, data: `${POLICY_SELECTORS.clipperRedo}${padUint256(1n)}${padAddress(KPR)}` });
  for (const c of set.keys()) assert.equal(redo(c), null);
  assert.match(redo(C2), /CALL_NOT_ALLOWLISTED/);
});

test("discovery is bounded: auctions capped (<= 256), failures per clipper isolated", async () => {
  const ids = Array.from({ length: 10 }, (_, i) => BigInt(i + 1));
  const rpc = mockRpc({ listIds: { [C1]: ids } });
  const d = await discoverSkyAuctions(rpc, { configuredClippers: new Map([[C1, "ETH-A"], [C2, null]]), maxAuctions: 4 });
  assert.equal(d.auctions.length, 4);
  assert.equal(d.truncated, true);
  assert.equal(d.errors.length, 1);
  assert.equal(d.errors[0].clipper, C2);
  const big = await discoverSkyAuctions(rpc, { configuredClippers: new Map([[C1, null]]), maxAuctions: 10_000 });
  assert.equal(big.auctions.length, 10);
  assert.ok(!rpc.log.some((e) => e.m === "multicall3"), "no Dog read without a Dog address");
});

test("a vault safe on the stored spot but unsafe after Spotter.poke is barked as [poke, bark], poke first", async () => {
  const rpc = mockRpc();
  const res = await scanSkyBarkRedo({ rpc, dogAddress: DOG, vatAddress: VAT, spotterAddress: SPOT, keeperAddress: KPR, vaults: [{ ilk: "ETH-A", urn: URN }], ethPriceUsdWad: 3000n * WAD });
  const o = res.opportunities[0];
  assert.equal(o.action, "SIMULATED_READY");
  assert.equal(o.pokeRequired, true);
  assert.equal(o.spotterAddress, SPOT);
  assert.equal(o.simAuctionId, "42");
  assert.equal(o.tx.to, DOG);
  const barkData = encodeDogBark("ETH-A", URN, KPR);
  assert.deepEqual(o.pokeBarkTx, { to: MC, data: encodeSkyPokeBark({ spotter: SPOT, dog: DOG, ilk: ILK_A, barkData }) });
  // simulation and gas estimate ran on the bundled tx (so the profit gate pays for poke + bark)
  assert.ok(rpc.log.some((e) => e.m === "estimateGas" && e.to === MC && e.data === o.pokeBarkTx.data));
  assert.ok(!rpc.log.some((e) => e.m === "eth_call" && e.to === DOG), "never simulates a bare bark that would revert");

  const built = buildKeeperLivePlans({ keepers: { sky_bark_redo: res }, ethPriceUsdWad: 3000n * WAD, beneficiary: KPR });
  const { plans, skipped } = applySkyPokeBark({ plans: built.plans, keepers: { sky_bark_redo: res }, spotterAddress: SPOT });
  assert.equal(plans.length, 1);
  assert.deepEqual(skipped, []);
  const p = plans[0];
  assert.equal(p.to, MC);
  assert.equal(p.data, encodeSkyPokeBark({ spotter: SPOT, dog: DOG, ilk: ILK_A, barkData: built.plans[0].data }));
  const iPoke = p.data.indexOf(SKY_SELECTORS.spotterPoke.slice(2) + ILK_A.slice(2));
  const iBark = p.data.indexOf(SKY_SELECTORS.dogBark.slice(2) + ILK_A.slice(2));
  assert.ok(iPoke > 0 && iBark > iPoke, "Spotter.poke precedes Dog.bark in the signed calldata");
  assert.ok(p.data.indexOf(padAddress(SPOT)) < p.data.indexOf(padAddress(DOG)));

  // a poke target other than the configured Spotter drops the plan; no Spotter configured -> no plan either
  assert.deepEqual(applySkyPokeBark({ plans: built.plans, keepers: { sky_bark_redo: res }, spotterAddress: C1 }), { plans: [], skipped: [{ id: built.plans[0].id, reason: "POKE_TARGET_NOT_CONFIGURED_SPOTTER" }] });
  assert.equal(applySkyPokeBark({ plans: built.plans, keepers: { sky_bark_redo: res }, spotterAddress: null }).plans.length, 0);

  // still disarmed-by-policy: the signer refuses (Multicall3, aggregate3) unless the owner lists it AND Spotter/Dog are configured
  const sigCfg = { prefix: "KEEPER", chains: new Map([[1, { chainId: 1 }]]) };
  const env = { KEEPER_SKY_DOG_ADDRESS: DOG, KEEPER_SKY_SPOTTER_ADDRESS: SPOT, KEEPER_BENEFICIARY_ADDRESS: KPR };
  assert.match(callPolicyProblem(buildEvmCallPolicy({ config: sigCfg, env }), { chainId: 1, to: p.to, data: p.data }), /CALL_NOT_ALLOWLISTED/);
  const owner = { ...env, KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ to: MC, selector: "0x82ad56cb", maxValueWei: "0" }]) };
  assert.equal(callPolicyProblem(buildEvmCallPolicy({ config: sigCfg, env: owner }), { chainId: 1, to: p.to, data: p.data }), null);
});

test("no Spotter configured, or poke does not lower the spot: no poke read, the healthy vault is skipped as before", async () => {
  const rpc = mockRpc();
  const res = await scanSkyBarkRedo({ rpc, dogAddress: DOG, vatAddress: VAT, keeperAddress: KPR, vaults: [{ ilk: "ETH-A", urn: URN }], ethPriceUsdWad: 3000n * WAD });
  assert.equal(res.opportunities[0].skipReason, "VAULT_HEALTHY_CANNOT_BARK");
  assert.ok(!touched(rpc.log, SPOT));
  const same = mockRpc({ pokedSpot: 2_100n * RAY });
  const res2 = await scanSkyBarkRedo({ rpc: same, dogAddress: DOG, vatAddress: VAT, spotterAddress: SPOT, keeperAddress: KPR, vaults: [{ ilk: "ETH-A", urn: URN }], ethPriceUsdWad: 3000n * WAD });
  assert.equal(res2.opportunities[0].skipReason, "VAULT_HEALTHY_CANNOT_BARK");
  assert.equal(res2.opportunities[0].pokeRequired, undefined);
  assert.ok(!same.log.some((e) => e.m === "eth_call"), "nothing simulated");
});

// ---- W67 Opus 5.5 review P1 + P2 regression probes (fail on 9124f7da, pass after fix) ----

const STRANGER = "0x8888888888888888888888888888888888888888";
const TOKEN = "0x9999999999999999999999999999999999999999";
const UNKNOWN = "0xdead00000000000000000000000000000000beef";

test("P1 review probe: Multicall3 aggregate3 refuses arbitrary inner calls (ERC20.transfer, 0xdeadbeef, Clipper.take) even with owner row", async () => {
  const sigCfg = { prefix: "KEEPER", chains: new Map([[1, { chainId: 1 }]]) };
  const ownerEnv = {
    KEEPER_SKY_DOG_ADDRESS: DOG,
    KEEPER_SKY_SPOTTER_ADDRESS: SPOT,
    KEEPER_BENEFICIARY_ADDRESS: KPR,
    KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ to: MC, selector: "0x82ad56cb", maxValueWei: "0" }]),
  };
  const policy = buildEvmCallPolicy({ config: sigCfg, env: ownerEnv });
  const erc20Transfer = encodeCall("0xa9059cbb", padAddress(STRANGER), padUint256(10n ** 24n));
  const unauthorizedTake = encodeClipperTake({ id: 1n, amt: 1n, max: 1n, who: STRANGER, data: "0x" });
  const probeData = encodeAggregate3([
    { target: TOKEN, allowFailure: false, callData: erc20Transfer },
    { target: UNKNOWN, allowFailure: false, callData: "0xdeadbeef" },
    { target: C1, allowFailure: false, callData: unauthorizedTake },
  ]);
  assert.match(callPolicyProblem(policy, { chainId: 1, to: MC, data: probeData }), /^MULTICALL3_ITEM_NOT_ALLOWED/);

  // Legitimate [Spotter.poke, Dog.bark] on chain 1 with allowFailure=false is allowed
  const validData = encodeSkyPokeBark({ spotter: SPOT, dog: DOG, ilk: ILK_A, barkData: encodeDogBark(ILK_A, URN, KPR) });
  assert.equal(callPolicyProblem(policy, { chainId: 1, to: MC, data: validData }), null);

  // End-to-end armed live session: probe is refused BEFORE signing/broadcast; legitimate poke-bark broadcasts
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w67-mc3-p1-"));
  try {
    const mock = createMockEvm({ onCall: () => ({ result: aggregate3Output([ok("0x"), ok(w(padUint256(42n)))]) }) });
    const env = armedEnv("KEEPER", { keyFile: writeKeyFile(dir), extra: ownerEnv });
    const session = await openEvmLiveSession({
      config: resolveLiveArming(env, keeperLiveSpec({})).config,
      env,
      stateDir: path.join(dir, "state"),
      deps: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [], onEvent: () => {} },
    });
    try {
      const bad = await session.executeOne({ id: "probe", chainId: 1, kind: "EOA", to: MC, data: probeData, value: 0n, expectedProfitWei: 10n ** 16n });
      assert.equal(bad.outcome, "POLICY_REFUSED");
      assert.match(bad.reason, /^MULTICALL3_ITEM_NOT_ALLOWED/);
      assert.equal(mock.state.relayLog.length, 0, "probe never reached any relay");

      // Wrong kpr beneficiary inside live session is refused before signing
      const wrongKprData = encodeSkyPokeBark({ spotter: SPOT, dog: DOG, ilk: ILK_A, barkData: encodeDogBark(ILK_A, URN, STRANGER) });
      const badKpr = await session.executeOne({ id: "bad-kpr", chainId: 1, kind: "EOA", to: MC, data: wrongKprData, value: 0n, expectedProfitWei: 10n ** 16n });
      assert.equal(badKpr.outcome, "POLICY_REFUSED");
      assert.match(badKpr.reason, /^MULTICALL3_BENEFICIARY_NOT_ALLOWED/);
      assert.equal(mock.state.relayLog.length, 0);

      const good = await session.executeOne({ id: "poke-bark", chainId: 1, kind: "EOA", to: MC, data: validData, value: 0n, expectedProfitWei: 10n ** 16n });
      assert.equal(good.outcome, "BROADCAST");
    } finally {
      session.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("P1 Multicall3 aggregate3 strict enforcement: chainId, allowFailure, targets, count, nesting, beneficiary, ABI hygiene", () => {
  const poke = { target: SPOT, allowFailure: false, callData: encodeSpotterPoke(ILK_A) };
  const bark = { target: DOG, allowFailure: false, callData: encodeDogBark(ILK_A, URN, KPR) };
  const valid = encodeAggregate3([poke, bark]);
  const mcRow = (extra = {}) => JSON.stringify([{ to: MC, selector: "0x82ad56cb", maxValueWei: "0", ...extra }]);
  const baseEnv = {
    KEEPER_SKY_DOG_ADDRESS: DOG,
    KEEPER_SKY_SPOTTER_ADDRESS: SPOT,
    KEEPER_BENEFICIARY_ADDRESS: KPR,
    KEEPER_ALLOWED_CALLS_JSON: mcRow(),
  };
  const cfg = (cids = [1], prefix = "KEEPER") => ({ prefix, chains: new Map(cids.map((id) => [id, { chainId: id }])) });
  const check = (data, { chainId = 1, env = baseEnv, chains = [1], prefix = "KEEPER", signerAddress = null, value = 0n } = {}) =>
    callPolicyProblem(buildEvmCallPolicy({ config: cfg(chains, prefix), env, signerAddress }), { chainId, to: MC, data, value });

  assert.equal(check(valid), null, "legitimate [Spotter.poke, Dog.bark] on chain 1 passes");

  // Non-mainnet chainId refused even with explicit owner row on that chain
  assert.match(check(valid, { chainId: 8453, chains: [1, 8453], env: { ...baseEnv, KEEPER_ALLOWED_CALLS_JSON: mcRow({ chainId: 8453 }) } }), /^MULTICALL3_CHAIN_NOT_ALLOWED/);

  // Non-zero value refused even if owner row set maxValueWei > 0
  assert.match(check(valid, { value: 1n, env: { ...baseEnv, KEEPER_ALLOWED_CALLS_JSON: mcRow({ maxValueWei: "10" }) } }), /^MULTICALL3_VALUE_NOT_ALLOWED/);

  // Unset Spotter / Dog / disabled Sky / non-KEEPER prefix fail closed
  assert.match(check(valid, { env: { KEEPER_SKY_DOG_ADDRESS: DOG, KEEPER_ALLOWED_CALLS_JSON: mcRow() } }), /^MULTICALL3_SPOTTER_NOT_CONFIGURED/);
  assert.match(check(valid, { env: { KEEPER_SKY_SPOTTER_ADDRESS: SPOT, KEEPER_ALLOWED_CALLS_JSON: mcRow() } }), /^MULTICALL3_DOG_NOT_CONFIGURED/);
  assert.match(check(valid, { env: { ...baseEnv, KEEPER_ENABLE_SKY: "0" } }), /^MULTICALL3_SPOTTER_NOT_CONFIGURED/);
  assert.match(check(valid, { prefix: "HIDDEN_EDGES", env: { ...baseEnv, HIDDEN_EDGES_ALLOWED_CALLS_JSON: mcRow() } }), /^MULTICALL3_SPOTTER_NOT_CONFIGURED/);

  // allowFailure=true on either item refused
  assert.match(check(encodeAggregate3([{ ...poke, allowFailure: true }, bark])), /^MULTICALL3_ALLOW_FAILURE_NOT_ALLOWED/);
  assert.match(check(encodeAggregate3([poke, { ...bark, allowFailure: true }])), /^MULTICALL3_ALLOW_FAILURE_NOT_ALLOWED/);

  // Wrong Spotter / Dog / reversed order / wrong selector / mismatched ilk / wrong length
  assert.match(check(encodeAggregate3([{ ...poke, target: STRANGER }, bark])), /^MULTICALL3_ITEM_NOT_ALLOWED/);
  assert.match(check(encodeAggregate3([poke, { ...bark, target: STRANGER }])), /^MULTICALL3_ITEM_NOT_ALLOWED/);
  assert.match(check(encodeAggregate3([bark, poke])), /^MULTICALL3_ITEM_NOT_ALLOWED/);
  assert.match(check(encodeAggregate3([poke, { target: DOG, allowFailure: false, callData: encodeDogBark(ILK_B, URN, KPR) }])), /^MULTICALL3_ITEM_NOT_ALLOWED/);
  assert.match(check(encodeAggregate3([{ ...poke, callData: `${poke.callData}00` }, bark])), /^MULTICALL3_ITEM_NOT_ALLOWED/);
  assert.match(check(encodeAggregate3([poke, { ...bark, callData: `${bark.callData}00` }])), /^MULTICALL3_ITEM_NOT_ALLOWED/);

  // Wrong call count (0, 1, 3) refused
  assert.match(check(encodeAggregate3([])), /^MULTICALL3_ITEM_NOT_ALLOWED/);
  assert.match(check(encodeAggregate3([poke])), /^MULTICALL3_ITEM_NOT_ALLOWED/);
  assert.match(check(encodeAggregate3([poke, bark, poke])), /^MULTICALL3_ITEM_NOT_ALLOWED/);

  // Nested Multicall3 refused (either slot, or any call targeting Multicall3)
  assert.match(check(encodeAggregate3([{ target: MC, allowFailure: false, callData: valid }, bark])), /^MULTICALL3_NESTED_NOT_ALLOWED/);
  assert.match(check(encodeAggregate3([poke, { target: MC, allowFailure: false, callData: valid }])), /^MULTICALL3_NESTED_NOT_ALLOWED/);
  assert.match(check(encodeAggregate3([{ target: MC, allowFailure: false, callData: "0x252dba42" }, bark])), /^MULTICALL3_NESTED_NOT_ALLOWED/);

  // Beneficiary enforcement: configured KEEPER_BENEFICIARY_ADDRESS or fallback signerAddress; zero kpr always refused
  assert.match(check(encodeAggregate3([poke, { target: DOG, allowFailure: false, callData: encodeDogBark(ILK_A, URN, STRANGER) }])), /^MULTICALL3_BENEFICIARY_NOT_ALLOWED/);
  const noBenEnv = { KEEPER_SKY_DOG_ADDRESS: DOG, KEEPER_SKY_SPOTTER_ADDRESS: SPOT, KEEPER_ALLOWED_CALLS_JSON: mcRow() };
  assert.equal(check(encodeAggregate3([poke, { target: DOG, allowFailure: false, callData: encodeDogBark(ILK_A, URN, KPR) }]), { env: noBenEnv, signerAddress: KPR }), null);
  assert.match(check(encodeAggregate3([poke, { target: DOG, allowFailure: false, callData: encodeDogBark(ILK_A, URN, STRANGER) }]), { env: noBenEnv, signerAddress: KPR }), /^MULTICALL3_BENEFICIARY_NOT_ALLOWED/);
  assert.match(check(encodeAggregate3([poke, { target: DOG, allowFailure: false, callData: encodeDogBark(ILK_A, URN, ZERO_ADDRESS) }]), { env: noBenEnv }), /^MULTICALL3_ITEM_NOT_ALLOWED/);

  // Strict ABI hygiene: trailing bytes, dirty target padding, dirty bool word, dirty right-padding, dirty bark kpr padding, truncated
  assert.match(check(`${valid}${"00".repeat(32)}`), /^MULTICALL3_CALLDATA_MALFORMED/, "trailing 32 zero bytes");
  assert.match(check(`${valid}00`), /^MULTICALL3_CALLDATA_MALFORMED/, "trailing single byte");
  assert.match(check(`0x82ad56cb${"f".repeat(64)}`), /^MULTICALL3_CALLDATA_MALFORMED/, "truncated");
  const dirtyTarget = valid.replace(padAddress(SPOT), `000000000000000000000001${SPOT.slice(2)}`);
  assert.notEqual(dirtyTarget, valid);
  assert.match(check(dirtyTarget), /^MULTICALL3_CALLDATA_MALFORMED/, "dirty address upper padding");
  const dirtyBool = valid.replace(`${padAddress(SPOT)}${padBool(false)}`, `${padAddress(SPOT)}${padUint256(2n)}`);
  assert.notEqual(dirtyBool, valid);
  assert.match(check(dirtyBool), /^MULTICALL3_CALLDATA_MALFORMED/, "dirty allowFailure bool word");
  const pokeRightPad = `${poke.callData.slice(2)}${"00".repeat(28)}`;
  const dirtyRightPad = valid.replace(pokeRightPad, `${poke.callData.slice(2)}${"00".repeat(27)}01`);
  assert.notEqual(dirtyRightPad, valid);
  assert.match(check(dirtyRightPad), /^MULTICALL3_CALLDATA_MALFORMED/, "dirty callData right-padding");
  const dirtyBarkKpr = valid.replace(padAddress(KPR), `000000000000000000000001${KPR.slice(2)}`);
  assert.notEqual(dirtyBarkKpr, valid);
  assert.match(check(dirtyBarkKpr), /^MULTICALL3_CALLDATA_MALFORMED/, "dirty Dog.bark kpr padding");
  const badOuterOff = `0x82ad56cb${padUint256(64n)}${valid.slice(10 + 64)}`;
  assert.equal(decodeMulticall3Aggregate3(badOuterOff), null, "non-canonical outer offset rejected");
  assert.match(check(badOuterOff), /^MULTICALL3_CALLDATA_MALFORMED/, "non-canonical outer offset refused");
  // Overlapping tuple offsets (both heads point to tuple 0) rejected
  const overlapHeads = valid.replace(padUint256(256n), padUint256(64n));
  assert.notEqual(overlapHeads, valid);
  assert.equal(decodeMulticall3Aggregate3(overlapHeads), null, "overlapping tuple offsets rejected");
  assert.match(check(overlapHeads), /^MULTICALL3_CALLDATA_MALFORMED/, "overlapping tuple offsets refused");
  // Invalid non-zero KEEPER_BENEFICIARY_ADDRESS fails closed
  assert.match(check(valid, { env: { ...baseEnv, KEEPER_BENEFICIARY_ADDRESS: "0xnotvalid" } }), /^MULTICALL3_BENEFICIARY_NOT_ALLOWED/);
});

test("P2 review probe: Clipper.list() returning 300 active auctions is bounded (truncated: true) without dropping the clipper", async () => {
  const ids = Array.from({ length: 300 }, (_, i) => BigInt(i + 1));
  const rpc = mockRpc({ listIds: { [C1]: ids } });

  // Direct discoverClipperAuctions with 300 active auctions does not throw and bounds cleanly to maxAuctions
  const direct = await discoverClipperAuctions(rpc, { clipper: C1, ilkLabel: "ETH-A", maxAuctions: 100 });
  assert.equal(direct.length, 100);
  assert.equal(direct[99].auctionId, 100n);

  // Bounded at custom cap (64)
  const d64 = await discoverSkyAuctions(rpc, { configuredClippers: new Map([[C1, "ETH-A"]]), maxAuctions: 64 });
  assert.deepEqual(d64.errors, [], "clipper must NOT be dropped on >256 active auctions");
  assert.equal(d64.auctions.length, 64);
  assert.equal(d64.truncated, true);
  assert.equal(d64.auctions[0].auctionId, 1n);
  assert.equal(d64.auctions[63].auctionId, 64n);

  // Bounded at the hard cap (256): 300 decoded -> 256 returned with truncated: true
  const d256 = await discoverSkyAuctions(rpc, { configuredClippers: new Map([[C1, "ETH-A"]]), maxAuctions: 256 });
  assert.deepEqual(d256.errors, []);
  assert.equal(d256.auctions.length, 256);
  assert.equal(d256.truncated, true);
  assert.equal(d256.auctions[255].auctionId, 256n);

  // End-to-end runner cycle with KEEPER_SKY_MAX_DISCOVERED_AUCTIONS=50 during a 300-auction wave
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w67-sky-wave-"));
  try {
    const cfg = loadRunnerConfig({
      KEEPER_LIVE_ARMED: "0",
      KEEPER_STATE_DIR: dir,
      KEEPER_ALLOW_STATIC_ETH_PRICE: "1",
      KEEPER_ETH_PRICE_USD: "3000",
      KEEPER_SKY_DOG_ADDRESS: DOG,
      KEEPER_SKY_MAX_DISCOVERED_AUCTIONS: "50",
      KEEPER_SKY_AUCTIONS_JSON: JSON.stringify([{ ilk: "ETH-A", clipper: C1, auctionId: "1" }]),
    });
    const out = await runKeeperCycle({ config: cfg, ethRpc: rpc, now: () => 1_700_000_000_000 });
    const sky = out.keepers.sky_bark_redo;
    assert.equal(sky.status, "ok");
    assert.deepEqual(sky.discovery, { ok: true, clippersListed: 1, discovered: 50, truncated: true, notConfigured: 0, errors: 0 });
    assert.equal(sky.scannedAuctions, 50);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }

  // Decode safety ceiling (>10,000) still fails closed to protect memory against hostile RPCs
  const hugeHeader = w(padUint256(32n), padUint256(10_001n));
  assert.throws(() => decodeUint256Array(hugeHeader), /uint256\[\] too long/);
});

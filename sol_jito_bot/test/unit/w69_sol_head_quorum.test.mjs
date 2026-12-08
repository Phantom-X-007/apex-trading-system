/**
 * W69 (Lane B): the cross-provider head quorum of sol_rpc_safety (fetchChainHead, fetchQuorumBlockhash,
 * fetchQuorumPrioritizationFees) and the speed-stack cache built on it. The attack-matrix cells live in
 * w69_live_input_attack_matrix.test.mjs; this file pins the five ways a sibling quorum fix failed review:
 *   1. comparing a field with itself instead of provider A against provider B (hostile provider in either position);
 *   2. refusing honest providers one slot apart (they are confirmed at the lower common slot);
 *   3. remembering a provider that was down once (it is asked again on the next read);
 *   4. treating equivalent encodings (integer vs integer string) as a disagreement;
 *   5. counting a missing answer as agreement.
 * Every endpoint is the attack simulator; disarmed (SOL_JITO_LIVE_ARMED=0); nothing is signed or sent.
 */
import assert from "node:assert/strict";
import test from "node:test";

import { createBlockhashLeaderCache } from "../../blockhash_leader_cache.mjs";
import { createSolanaReadOnlyRpcClient, fetchQuorumSolHead } from "../../sol_rpc_safety.mjs";
import { SolTransportDown, createSolanaNode, createSolanaWorld, solPersona, solanaFetch } from "../../../tests/node/live_input_attack_sim_solana.mjs";

const ENV0 = Object.freeze({ SOL_JITO_LIVE_ARMED: "0" });
const HEAD = 400_000_000;
const URLS = ["https://a-provider.invalid/rpc", "https://b-provider.invalid/rpc", "https://c-provider.invalid/rpc"];
const world = () => createSolanaWorld({ headSlot: HEAD, feeAt: (s) => 5_000 + (s % 20) * 1_000 });
const client = (nodes, urls = URLS) =>
  createSolanaReadOnlyRpcClient({ rpcUrls: urls.slice(0, nodes.length), fetchImpl: solanaFetch(new Map(nodes.map((n, i) => [urls[i], n]))), env: ENV0, nowFn: () => 0 });
const head = (nodes) => client(nodes).fetchChainHead("confirmed");
const refusal = (code) => (err) => err?.code === code;
const strip = ({ slot, blockHeight, blockhash, lastValidBlockHeight, p50MicroLamportsPerCu, p75MicroLamportsPerCu }) => ({ slot, blockHeight, blockhash, lastValidBlockHeight, p50MicroLamportsPerCu, p75MicroLamportsPerCu });

test("baseline: two honest providers on one slot give the head in one parallel round trip (no isBlockhashValid)", async () => {
  const w = world();
  const a = solPersona.honest(w);
  const b = solPersona.honest(w);
  const h = await head([a, b]);
  assert.equal(h.slot, BigInt(HEAD));
  assert.equal(h.blockhash, w.canon.blockhash(HEAD));
  assert.ok(h.p75MicroLamportsPerCu > 0n);
  assert.equal(a.count("isBlockhashValid") + b.count("isBlockhashValid"), 0);
});

test("1. A vs B, never A vs A: a fork, a fee spoof or a lastValidBlockHeight lie is refused in EITHER provider position", async () => {
  const w = world();
  const fork = () => solPersona.forked(w, { label: "fork-b" });
  const fees = () => solPersona.feeSpoofer(w, { fee: 5_000_000 });
  const lastValid = () => solPersona.liar(w, { lie: (m, out) => (m === "getLatestBlockhash" ? { ...out, value: { ...out.value, lastValidBlockHeight: out.value.lastValidBlockHeight + 1 } } : undefined) });
  for (const [make, code] of [[fork, "HEAD_PROVIDER_DISAGREEMENT"], [fees, "HEAD_FEE_DISAGREEMENT"], [lastValid, "HEAD_PROVIDER_DISAGREEMENT"]]) {
    await assert.rejects(head([make(), solPersona.honest(w)]), refusal(code), `${code}: hostile first`);
    await assert.rejects(head([solPersona.honest(w), make()]), refusal(code), `${code}: hostile second`);
    // with a third honest provider the lie is still refused (a disagreement is never outvoted into the head)
    await assert.rejects(head([solPersona.honest(w), solPersona.honest(w), make()]), refusal(code), `${code}: hostile third of three`);
  }
  // the same URL twice is ONE provider: no quorum, whatever it answers
  const one = solPersona.honest(w);
  await assert.rejects(client([one, one], ["https://x.same-host.io/1", "https://y.same-host.io/2"]).fetchChainHead("confirmed"), refusal("HEAD_QUORUM_UNMET"));
});

test("2. honest providers one slot apart are confirmed at the LOWER common slot; a fork one slot apart is refused", async () => {
  const w = world();
  for (const order of [0, 1]) {
    const ahead = solPersona.honest(w);
    const behind = solPersona.stale(w, { slotsBehind: 1 });
    const h = await head(order ? [behind, ahead] : [ahead, behind]);
    assert.equal(h.slot, BigInt(HEAD - 1), "the lower common slot");
    assert.equal(h.blockhash, w.canon.blockhash(HEAD - 1));
    assert.equal(h.blockHeight, BigInt(w.canon.blockHeight(HEAD)), "the highest confirmed height");
    // the provider ahead confirmed the lower slot's blockhash, pinned at that slot
    const confirm = ahead.log.filter((r) => r.method === "isBlockhashValid");
    assert.equal(confirm.length, 1);
    assert.deepEqual(confirm[0].params, [w.canon.blockhash(HEAD - 1), { commitment: "confirmed", minContextSlot: HEAD - 1 }]);
    assert.equal(behind.count("isBlockhashValid"), 0);
  }
  // a fork one slot behind or ahead: the provider ahead does not know the lower blockhash
  await assert.rejects(head([solPersona.honest(w), solPersona.forked(w, { lead: -1, label: "fork-behind" })]), refusal("HEAD_PROVIDER_DISAGREEMENT"));
  await assert.rejects(head([solPersona.forked(w, { lead: 1, label: "fork-ahead" }), solPersona.honest(w)]), refusal("HEAD_PROVIDER_DISAGREEMENT"));
  // the speed-stack cache serves the same lower-slot head
  const cache = createBlockhashLeaderCache({ rpc: client([solPersona.stale(w, { slotsBehind: 1 }), solPersona.honest(w)]), env: ENV0, nowFn: () => 1_000, timers: { setInterval: () => null, clearInterval: () => {} } });
  await cache.refreshBlockhash();
  await cache.refreshFees();
  const ch = cache.getChainHead({ nowMs: 1_000 });
  assert.equal(ch.slot, BigInt(HEAD - 1));
  assert.equal(ch.blockhash, w.canon.blockhash(HEAD - 1));
});

test("3. a provider that was down is asked again on the next read (never remembered as down / never dropped for life)", async () => {
  const w = world();
  let down = true;
  const flakyNode = createSolanaNode({ view: w.canon, name: "flaky", hooks: { request: () => { if (down) throw new SolTransportDown(); return undefined; } } });
  const rpc = client([flakyNode, solPersona.honest(w)]);
  await assert.rejects(rpc.fetchChainHead("confirmed"), refusal("HEAD_QUORUM_UNMET"));
  await assert.rejects(rpc.fetchQuorumPrioritizationFees(), refusal("HEAD_QUORUM_UNMET"));
  down = false;
  const h = await rpc.fetchChainHead("confirmed");
  assert.equal(h.slot, BigInt(HEAD));
  assert.ok((await rpc.fetchQuorumPrioritizationFees()).p75MicroLamportsPerCu > 0n);
  // the cache recovers the same way: refused while one provider is down, served once it answers again
  down = true;
  let now = 1_000;
  const cache = createBlockhashLeaderCache({ rpc: client([flakyNode, solPersona.honest(w)]), env: ENV0, nowFn: () => now, timers: { setInterval: () => null, clearInterval: () => {} } });
  await cache.refreshBlockhash();
  assert.equal(cache.getBlockhash({ nowMs: now }).reason, "HEAD_QUORUM_UNMET");
  down = false;
  now += 10;
  await cache.refreshBlockhash();
  await cache.refreshFees();
  assert.equal(cache.getChainHead({ nowMs: now }).slot, BigInt(HEAD));
});

test("4. equivalent encodings agree: integers as decimal strings are the same head as JSON integers", async () => {
  const w = world();
  const honest = await head([solPersona.honest(w), solPersona.honest(w)]);
  const asStrings = solPersona.liar(w, {
    name: "string-ints",
    lie: (m, out) => {
      if (m === "getLatestBlockhash") return { context: { ...out.context, slot: String(out.context.slot) }, value: { ...out.value, lastValidBlockHeight: String(out.value.lastValidBlockHeight) } };
      if (m === "getBlockHeight" || m === "getSlot") return String(out);
      if (m === "getRecentPrioritizationFees") return out.map((r) => ({ slot: String(r.slot), prioritizationFee: String(r.prioritizationFee) }));
      return undefined;
    },
  });
  assert.deepEqual(strip(await head([asStrings, solPersona.honest(w)])), strip(honest));
  assert.deepEqual(strip(await head([solPersona.honest(w), asStrings])), strip(honest));
});

test("5. a missing answer is never agreement: no / null / non-boolean confirmation, an empty fee window, one answer of two", async () => {
  const w = world();
  const behind = () => solPersona.stale(w, { slotsBehind: 1 });
  const confirmAs = (value) => solPersona.liar(w, { lie: (m, out) => (m === "isBlockhashValid" ? { context: out.context, value } : undefined) });
  for (const value of [null, "true", 1]) {
    await assert.rejects(head([behind(), confirmAs(value)]), refusal("HEAD_QUORUM_UNMET"), `isBlockhashValid value ${JSON.stringify(value)}`);
  }
  const noConfirm = createSolanaNode({ view: w.canon, name: "no-confirm", hooks: { request: (m) => (m === "isBlockhashValid" ? { error: { code: -32601, message: "Method not found" } } : undefined) } });
  await assert.rejects(head([behind(), noConfirm]), refusal("HEAD_QUORUM_UNMET"));
  const emptyFees = solPersona.liar(w, { lie: (m) => (m === "getRecentPrioritizationFees" ? [] : undefined) });
  await assert.rejects(head([emptyFees, solPersona.honest(w)]), refusal("HEAD_FEE_WINDOW_INCOMPLETE"));
  const noContext = solPersona.unattested(w);
  await assert.rejects(head([solPersona.honest(w), noContext]), refusal("HEAD_CONTEXT_SLOT_MISSING"));
  // one configured provider, or a quorum function handed fewer than two: refused before any read
  await assert.rejects(fetchQuorumSolHead([{ provider: "solo", call: async () => assert.fail("must not read") }]), refusal("HEAD_QUORUM_UNMET"));
  await assert.rejects(client([solPersona.honest(w)]).fetchChainHead("confirmed"), refusal("HEAD_QUORUM_UNMET"));
});

test("5b. an isBlockhashValid 'true' without its own context.slot >= the confirmed slot is no confirmation (review fix)", async () => {
  const w = world();
  const behind = () => solPersona.stale(w, { slotsBehind: 1 });
  const confirmed = HEAD - 1; // the common (lower) slot the ahead provider is asked to confirm
  const confirmWith = (context) => solPersona.liar(w, { lie: (m, out) => (m === "isBlockhashValid" ? { ...(context === undefined ? {} : { context }), value: true } : undefined) });
  for (const context of [undefined, null, {}, { apiVersion: "2.2.7" }, { slot: null }, { slot: "x" }, { slot: 1.5 }, { slot: confirmed - 1 }, { slot: 0 }]) {
    await assert.rejects(head([behind(), confirmWith(context)]), refusal("HEAD_QUORUM_UNMET"), `context ${JSON.stringify(context)}`);
    await assert.rejects(head([confirmWith(context), behind()]), refusal("HEAD_QUORUM_UNMET"), `context ${JSON.stringify(context)} (swapped)`);
  }
  // honest: answered at the confirmed slot or past it (integer or integer string) is a confirmation
  for (const slot of [confirmed, HEAD, String(HEAD)]) {
    const got = await head([behind(), confirmWith({ slot })]);
    assert.equal(got.slot, BigInt(confirmed));
  }
});

test("latency: same slot = 1 parallel wave over both providers; one slot apart = exactly 1 more wave (isBlockhashValid only)", async () => {
  const w = world();
  const waves = async (nodes) => {
    const base = solanaFetch(new Map(nodes.map((n, i) => [URLS[i], n])));
    let inFlight = 0;
    let count = 0;
    let maxHosts = 0;
    const hosts = new Set();
    const fetchImpl = async (url, init) => {
      if (inFlight === 0) count += 1;
      inFlight += 1;
      hosts.add(new URL(String(url)).host);
      maxHosts = Math.max(maxHosts, hosts.size);
      await new Promise((r) => setImmediate(r));
      try {
        return await base(url, init);
      } finally {
        inFlight -= 1;
        if (inFlight === 0) hosts.clear();
      }
    };
    await createSolanaReadOnlyRpcClient({ rpcUrls: URLS.slice(0, nodes.length), fetchImpl, env: ENV0, nowFn: () => 0 }).fetchChainHead("confirmed");
    return { waves: count, maxHosts };
  };
  assert.deepEqual(await waves([solPersona.honest(w), solPersona.honest(w)]), { waves: 1, maxHosts: 2 });
  assert.deepEqual(await waves([solPersona.honest(w), solPersona.stale(w, { slotsBehind: 1 })]), { waves: 2, maxHosts: 2 });
});

// ---------------------------------------------------------------------------------------------------------------------
// #818 round 4 (Codex): every piece of head metadata the bots use is corroborated, not taken from one provider.
// ---------------------------------------------------------------------------------------------------------------------
const VALIDITY = 150n;
const heightAt = (w, slot) => BigInt(w.canon.blockHeight(slot));
/** An honest node `slotsBehind` slots back whose answers `lie(method, out)` rewrites (undefined = unchanged). */
const lyingNode = (w, { slotsBehind = 0, lie, name = "liar" }) =>
  createSolanaNode({ view: w.canon, name, hooks: { ...(slotsBehind ? { head: (v) => v.head - slotsBehind } : {}), result: (m, out) => lie(m, out) } });
const lieExpiry = (delta) => (m, out) => (m === "getLatestBlockhash" ? { ...out, value: { ...out.value, lastValidBlockHeight: out.value.lastValidBlockHeight + delta } } : undefined);
const lieHeight = (delta) => (m, out) => (m === "getBlockHeight" ? out + delta : undefined);

test("r4 honest baseline: one slot apart still gives a head; its expiry is never below the blockhash's true expiry", async () => {
  const w = world();
  for (const order of [0, 1]) {
    const nodes = [solPersona.honest(w), solPersona.stale(w, { slotsBehind: 1 })];
    const h = await head(order ? nodes.reverse() : nodes);
    assert.equal(h.slot, BigInt(HEAD - 1));
    assert.equal(h.blockhash, w.canon.blockhash(HEAD - 1));
    assert.equal(h.blockHeight, heightAt(w, HEAD));
    const trueExpiry = heightAt(w, HEAD - 1) + VALIDITY;
    // one provider at the confirmed slot: the highest expiry inside the corroborated band [true, true + 1 slot]
    assert.ok(h.lastValidBlockHeight >= trueExpiry && h.lastValidBlockHeight <= trueExpiry + 1n, `${h.lastValidBlockHeight} vs ${trueExpiry}`);
    assert.ok(h.p75MicroLamportsPerCu > 0n);
  }
  // two providers at the confirmed slot agree on its exact expiry, whatever a third provider ahead reports
  const three = await head([solPersona.stale(w, { slotsBehind: 1 }), solPersona.honest(w), solPersona.stale(w, { slotsBehind: 1 })]);
  assert.equal(three.slot, BigInt(HEAD - 1));
  assert.equal(three.lastValidBlockHeight, heightAt(w, HEAD - 1) + VALIDITY);
  // a lagging getBlockHeight read (30 slots old) is floored at the height its own blockhash implies: same head as honest
  const lagging = lyingNode(w, { slotsBehind: 1, lie: lieHeight(-30) });
  const honestPair = await head([solPersona.honest(w), solPersona.stale(w, { slotsBehind: 1 })]);
  assert.deepEqual(strip(await head([solPersona.honest(w), lagging])), strip(honestPair));
  assert.deepEqual(strip(await head([lagging, solPersona.honest(w)])), strip(honestPair));
});

test("r4: one provider alone never sets the expiry or the block height (one slot apart, either position)", async () => {
  const w = world();
  const cases = [
    // the provider at the confirmed slot shortens its expiry (the journal would mark a landable tx EXPIRED early) ...
    ["confirmed-slot expiry -5", () => lyingNode(w, { slotsBehind: 1, lie: lieExpiry(-5) })],
    // ... or extends it by 10 blocks (the old bound allowed up to height + 150 + maxSlotLag)
    ["confirmed-slot expiry +10", () => lyingNode(w, { slotsBehind: 1, lie: lieExpiry(10) })],
    // the provider ahead inflates the block height (still below its own expiry, so its own answer looks fine)
    ["ahead height +100", () => lyingNode(w, { lie: lieHeight(100) })],
    // the provider ahead reports an expiry outside what one slot of chain growth allows
    ["ahead expiry +5", () => lyingNode(w, { lie: lieExpiry(5) })],
    ["ahead expiry -5", () => lyingNode(w, { lie: lieExpiry(-5) })],
  ];
  for (const [label, hostile] of cases) {
    const behindHostile = label.startsWith("confirmed");
    const honest = () => (behindHostile ? solPersona.honest(w) : solPersona.stale(w, { slotsBehind: 1 }));
    await assert.rejects(head([hostile(), honest()]), refusal("HEAD_PROVIDER_DISAGREEMENT"), `${label}: hostile first`);
    await assert.rejects(head([honest(), hostile()]), refusal("HEAD_PROVIDER_DISAGREEMENT"), `${label}: hostile second`);
  }
  // the speed-stack cache (the blockhash and expiry live transactions are signed and journaled with) refuses the same lie
  const cache = createBlockhashLeaderCache({ rpc: client([lyingNode(w, { slotsBehind: 1, lie: lieExpiry(-5) }), solPersona.honest(w)]), env: ENV0, nowFn: () => 1_000, timers: { setInterval: () => null, clearInterval: () => {} } });
  await cache.refreshBlockhash().catch(() => {});
  assert.equal(cache.getBlockhash({ nowMs: 1_000 }).reason, "HEAD_PROVIDER_DISAGREEMENT");
});

test("r4: the priority fee is bounded by every provider: one provider can only lower it inside the 2x band, never raise it", async () => {
  const w = world();
  const honestFees = await head([solPersona.honest(w), solPersona.honest(w)]);
  const scaled = (k) => solPersona.liar(w, { lie: (m, out) => (m === "getRecentPrioritizationFees" ? out.map((r) => ({ ...r, prioritizationFee: Math.round(r.prioritizationFee * k) })) : undefined) });
  for (const order of [0, 1]) {
    const pair = (k) => (order ? [solPersona.honest(w), scaled(k)] : [scaled(k), solPersona.honest(w)]);
    // inflated inside the band: the honest price, never the inflated one
    const up = await head(pair(1.9));
    assert.equal(up.p75MicroLamportsPerCu, honestFees.p75MicroLamportsPerCu);
    assert.equal(up.p50MicroLamportsPerCu, honestFees.p50MicroLamportsPerCu);
    // deflated inside the band: lower (cheaper, the bundle may not land), never below half the honest price - 500
    const down = await head(pair(0.6));
    assert.ok(down.p75MicroLamportsPerCu < honestFees.p75MicroLamportsPerCu);
    assert.ok(down.p75MicroLamportsPerCu * 2n + 1_000n >= honestFees.p75MicroLamportsPerCu);
    // outside the band either way: refused
    await assert.rejects(head(pair(2.5)), refusal("HEAD_FEE_DISAGREEMENT"));
    await assert.rejects(head(pair(0.4)), refusal("HEAD_FEE_DISAGREEMENT"));
  }
  // with three providers the price is the middle one: a single provider at either edge of the band does not move it
  for (const k of [1.9, 0.6]) {
    for (const pos of [0, 1, 2]) {
      const nodes = [solPersona.honest(w), solPersona.honest(w)];
      nodes.splice(pos, 0, scaled(k));
      const got = await head(nodes);
      assert.equal(got.p75MicroLamportsPerCu, honestFees.p75MicroLamportsPerCu, `k=${k} pos=${pos}`);
    }
  }
});

/**
 * W69 #824 round 3 (lane-b, OpenAI review of bd09595d merged with #827 at 4a7f0614): with the signer quorum
 * (deps.quorumProviders 2), two honest providers one block apart (N and N + 1) and a plan whose floor is the newer
 * head (minBlockNumber N + 1: hidden_edges' freshBlock, keepers' pricedAtBlock) were refused STALE_HEAD
 * (HEAD_BEHIND_PLAN) and nothing was sent, because the quorum is confirmed at the LOWER common block. Now the
 * endpoints with no usable head are read again, in parallel, every HEAD_CATCH_UP_POLL_MS, for at most
 * HEAD_CATCH_UP_MS per chain per cycle; each answer passes the same judge and the same 2-distinct-provider rule.
 * Offline: in-memory chains (one per provider), throwaway test keys, real timers (the cap is wall-clock).
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";
import { GWEI, RPC_URL, RPC_URL_B, SEQUENCER_URL, armedEnv, createMockEvm, tempDir, word, wordAddr, writeKeyFile } from "./live_harness.mjs";

const ETH = 10n ** 18n;
const N = 20_000_000n;
const TARGET = "0x0000000000000000000000000000000000009001";
const CALLS = { TESTBOT_ALLOWED_CALLS_JSON: JSON.stringify([{ to: TARGET, selector: S.POLICY_SELECTORS.pegKeeperUpdate, maxValueWei: "0" }]) };
const KEEPER_BASE = { TESTBOT_MAX_FEE_GWEI_8453: "1", TESTBOT_MAX_PRIORITY_GWEI_8453: "50", TESTBOT_MAX_TX_COST_ETH_8453: "0.05" };
const HOST_A = new URL(RPC_URL).host;
const HOST_B = new URL(RPC_URL_B).host;
const RPC_URL_C = "https://rpc3.live.invalid/v2/THIRD_SECRET_TOKEN";
const HOST_C = new URL(RPC_URL_C).host;
const toQ = (n) => `0x${BigInt(n).toString(16)}`;
const isLatest = (body) => body.method === "eth_getBlockByNumber" && body.params?.[0] === "latest";
const chainOf = (head) => createMockEvm({ chainId: 8453, baseFeeWei: GWEI / 100n, headNumber: head, l1FeeUpperBoundWei: 10n ** 12n, onCall: () => ({ result: `0x${word(1n)}` }) });

/**
 * One Base chain served by two providers, each its own in-memory node (a at heads.a, b at heads.b). hook(host, body,
 * node) may answer a request itself (a JSON-RPC payload, or a Promise that never settles) or return null.
 * latest[host] counts that host's eth_getBlockByNumber("latest") reads once `counting` is on.
 */
async function withQuorumSession({ heads, hook = () => null, deps = {} }, fn) {
  const dir = tempDir("apex-w69-catchup-");
  const a = chainOf(heads.a);
  const b = chainOf(heads.b);
  const c = heads.c === undefined ? null : chainOf(heads.c);
  const ctl = { counting: false, latest: { [HOST_A]: 0, [HOST_B]: 0, ...(c ? { [HOST_C]: 0 } : {}) } };
  const fetchImpl = async (url, init) => {
    const host = new URL(url).host;
    const node = host === HOST_B ? b : host === HOST_C && c ? c : a;
    if (host === HOST_A || host === HOST_B || (c && host === HOST_C)) {
      const body = JSON.parse(init.body);
      if (ctl.counting && isLatest(body)) ctl.latest[host] += 1;
      const own = await hook(host, body, node, ctl);
      if (own) return { status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, ...own }) };
    }
    return node.fetchImpl(host === HOST_B || host === HOST_C ? String(url).replace(host, HOST_A) : url, init);
  };
  try {
    const env = armedEnv("TESTBOT", {
      keyFile: writeKeyFile(dir), chainId: 8453,
      extra: { ...CALLS, ...KEEPER_BASE, TESTBOT_SUBMIT_MODE_8453: "sequencer", TESTBOT_SEQUENCER_URLS_8453: SEQUENCER_URL, TESTBOT_LIVE_RPC_URLS_8453: c ? `${RPC_URL},${RPC_URL_B},${RPC_URL_C}` : `${RPC_URL},${RPC_URL_B}` },
    });
    const spec = { botId: "testbot", prefix: "TESTBOT", armedKey: "TESTBOT_LIVE_ARMED", defaultChainIds: [1], requiresV3: () => false, maxFeeCapsBaseOnly: true };
    const config = S.resolveLiveArming(env, spec).config;
    const session = await S.openEvmLiveSession({
      config, env, stateDir: path.join(dir, "state"),
      deps: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [], quorumProviders: 2, providerKeyOf: (u) => new URL(u).host, ...deps },
    });
    try {
      ctl.counting = true;
      await fn({ session, a, b, c, ctl, sent: () => a.state.sequencerLog.length + b.state.sequencerLog.length + (c ? c.state.sequencerLog.length : 0) });
    } finally {
      session.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

const plan = (mock, over = {}) => ({
  id: "p", source: "test", chainId: 8453, kind: "EOA", to: TARGET,
  data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(mock.signer.address)}`, value: 0n, expectedProfitWei: 12n * ETH / 1_000n, minBlockNumber: N + 1n, ...over,
});
/** The lagging host reaches N + 1 on its `on`-th latest read (1 = the quorum round, 2 = the first catch-up read). */
const catchesUpOn = (lagHost, on) => (host, body, node, ctl) => {
  if (host === lagHost && isLatest(body) && ctl.latest[host] >= on) node.state.headNumber = N + 1n;
  return null;
};
const lagOf = (lagHost) => (lagHost === HOST_A ? { a: N, b: N + 1n } : { a: N + 1n, b: N });

test("r3 honest skew: providers at N and N + 1, floor N + 1, the lagging one catches up: sent (either provider lagging)", async () => {
  for (const lagHost of [HOST_A, HOST_B]) {
    await withQuorumSession({ heads: lagOf(lagHost), hook: catchesUpOn(lagHost, 2) }, async ({ session, a, ctl, sent }) => {
      const r = await session.executeOne(plan(a));
      // before r3: STALE_HEAD "HEAD_BEHIND_PLAN: block N < N + 1" and nothing sent
      assert.equal(r.outcome, "BROADCAST", `${lagHost}: ${JSON.stringify(r)}`);
      assert.equal(sent(), 1);
      assert.ok(ctl.latest[lagHost] >= 2, "the lagging provider was read again");
    });
  }
});

test("r3 honest in-sync path: both at N + 1, no catch-up read (one latest read per provider), sent", async () => {
  await withQuorumSession({ heads: { a: N + 1n, b: N + 1n } }, async ({ session, a, ctl, sent }) => {
    const t0 = performance.now();
    const r = await session.executeOne(plan(a));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(sent(), 1);
    assert.deepEqual(ctl.latest, { [HOST_A]: 1, [HOST_B]: 1 });
    assert.ok(performance.now() - t0 < S.HEAD_CATCH_UP_POLL_MS * 4, "no wait on the in-sync path");
  });
});

test("r3 a catch-up that never arrives still refuses within the cap: STALE_HEAD HEAD_BEHIND_PLAN, nothing signed", async () => {
  await withQuorumSession({ heads: lagOf(HOST_A) }, async ({ session, a, ctl, sent }) => {
    const t0 = performance.now();
    const r = await session.executeOne(plan(a));
    const ms = performance.now() - t0;
    assert.equal(r.outcome, "STALE_HEAD", JSON.stringify(r));
    assert.match(r.reason, new RegExp(`^HEAD_BEHIND_PLAN: block ${N} < ${N + 1n} after \\d+ catch-up read\\(s\\)`));
    assert.equal(sent(), 0);
    assert.ok(ctl.latest[HOST_A] > 2 && ctl.latest[HOST_B] === 1, `only the lagging provider is polled: ${JSON.stringify(ctl.latest)}`);
    assert.ok(ms >= S.HEAD_CATCH_UP_MS - S.HEAD_CATCH_UP_POLL_MS && ms < S.HEAD_CATCH_UP_MS + 200, `${ms} ms`);
  });
  // a lagging provider that stops answering mid catch-up (a read that never settles) is no answer: refused within the cap
  const hang = (host, body, _node, ctl) => (host === HOST_A && isLatest(body) && ctl.latest[host] >= 2 ? new Promise(() => {}) : null);
  await withQuorumSession({ heads: lagOf(HOST_A), hook: hang, deps: { headCatchUpMs: 150 } }, async ({ session, a, sent }) => {
    const t0 = performance.now();
    const r = await session.executeOne(plan(a));
    assert.equal(r.outcome, "STALE_HEAD", JSON.stringify(r));
    assert.match(r.reason, /^HEAD_BEHIND_PLAN: /);
    assert.equal(sent(), 0);
    assert.ok(performance.now() - t0 < 150 + 200, "the hung read does not hold the plan past the cap");
  });
  // headCatchUpMs 0 turns it off: the round-2 refusal, no second read
  await withQuorumSession({ heads: lagOf(HOST_A), deps: { headCatchUpMs: 0 } }, async ({ session, a, ctl }) => {
    const r = await session.executeOne(plan(a));
    assert.equal(r.reason, `HEAD_BEHIND_PLAN: block ${N} < ${N + 1n} (nothing was signed)`);
    assert.equal(ctl.latest[HOST_A], 1);
  });
});

test("r3 hostile far-future head: never signed below the floor, never on one provider, a forged hash at the floor refuses", async () => {
  const FAR = N + 1_000n;
  const forged = `0x${"ee".repeat(32)}`;
  const hostileB = (forgeAtFloor) => (host, body, node, ctl) => {
    if (host === HOST_A) return catchesUpOn(HOST_A, 2)(host, body, node, ctl);
    if (body.method !== "eth_getBlockByNumber") return null;
    const ts = toQ(Math.floor(Date.now() / 1_000));
    if (body.params?.[0] === "latest") return { result: { number: toQ(FAR), hash: forged, baseFeePerGas: toQ(GWEI / 100n), timestamp: ts } };
    if (forgeAtFloor && BigInt(body.params[0]) === N + 1n) return { result: { number: toQ(N + 1n), hash: forged, baseFeePerGas: toQ(GWEI / 100n), timestamp: ts } };
    return null;
  };
  // A stays at N: B's far-future head alone is never a quorum, and A's N is below the floor
  await withQuorumSession({ heads: { a: N, b: N }, hook: (host, body, node, ctl) => (host === HOST_A ? null : hostileB(false)(host, body, node, ctl)) }, async ({ session, a, sent }) => {
    const r = await session.executeOne(plan(a));
    assert.equal(r.outcome, "STALE_HEAD", JSON.stringify(r));
    assert.match(r.reason, /^HEAD_BEHIND_PLAN: block 20000000 < 20000001/);
    assert.equal(sent(), 0);
  });
  // A catches up to N + 1; B forges block N + 1: HEAD_HASH_MISMATCH, nothing signed
  await withQuorumSession({ heads: { a: N, b: N + 1n }, hook: hostileB(true) }, async ({ session, a, sent }) => {
    const r = await session.executeOne(plan(a));
    assert.equal(r.outcome, "STALE_HEAD", JSON.stringify(r));
    assert.match(r.reason, /^HEAD_HASH_MISMATCH: /);
    assert.equal(sent(), 0);
  });
  // B claims the far head but serves the real N + 1: signed at N + 1 (the floor, confirmed by both), never at FAR
  await withQuorumSession({ heads: { a: N, b: N + 1n }, hook: hostileB(false) }, async ({ session, a, sent }) => {
    const r = await session.executeOne(plan(a));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(sent(), 1);
  });
  // a provider more than HEAD_CATCH_UP_MAX_BLOCKS behind the floor is not waited for (refused at once)
  await withQuorumSession({ heads: { a: N - 2n, b: N + 1n } }, async ({ session, a, ctl, sent }) => {
    const r = await session.executeOne(plan(a));
    assert.match(r.reason, /^HEAD_BEHIND_PLAN: block 19999998 < 20000001 \(nothing was signed\)/);
    assert.equal(ctl.latest[HOST_A], 1);
    assert.equal(sent(), 0);
  });
});

test("r3 the catch-up budget is per chain per cycle: 3 plans behind the floor wait one cap, not three", async () => {
  await withQuorumSession({ heads: lagOf(HOST_A) }, async ({ session, a, sent }) => {
    const t0 = performance.now();
    const res = await session.executePlans([plan(a, { id: "p1" }), plan(a, { id: "p2" }), plan(a, { id: "p3" })]);
    const ms = performance.now() - t0;
    assert.deepEqual(res.results.map((r) => r.outcome), ["STALE_HEAD", "STALE_HEAD", "STALE_HEAD"], JSON.stringify(res.results));
    assert.equal(sent(), 0);
    assert.ok(ms < S.HEAD_CATCH_UP_MS * 2, `${ms} ms for 3 plans`);
  });
});

// Codex review of b88bbb02 (round 3): B at the floor, A catches up on its first re-read, C (also behind) never answers
// its re-read. The re-reads used to race the cap as ONE batch, so C's silence discarded A's landed answer: refused
// HEAD_BEHIND_PLAN at ~306 ms with nothing sent. Each re-read now counts the moment it lands.
test("r3 review: a silent third provider never discards another provider's landed catch-up answer (sent at once)", async () => {
  const hook = (host, body, node, ctl) => {
    if (!isLatest(body)) return null;
    if (host === HOST_C && ctl.latest[host] >= 2) return new Promise(() => {}); // C: its re-read never settles
    if (host === HOST_A && ctl.latest[host] >= 2) node.state.headNumber = N + 1n; // A: caught up on its first re-read
    return null;
  };
  await withQuorumSession({ heads: { a: N, b: N + 1n, c: N }, hook }, async ({ session, a, ctl, sent }) => {
    const t0 = performance.now();
    const r = await session.executeOne(plan(a));
    const ms = performance.now() - t0;
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(sent(), 1);
    assert.ok(ms < S.HEAD_CATCH_UP_MS - S.HEAD_CATCH_UP_POLL_MS, `signed as soon as A + B agree, not after the cap: ${ms} ms`);
    assert.equal(ctl.latest[HOST_C], 2, "C's hanging read is not re-sent while it is in flight");
  });
  // control: with C answering (still behind) the same fixture sends too
  const answering = (host, body, node, ctl) => (host === HOST_A && isLatest(body) && ctl.latest[host] >= 2 ? ((node.state.headNumber = N + 1n), null) : null);
  await withQuorumSession({ heads: { a: N, b: N + 1n, c: N }, hook: answering }, async ({ session, a, sent }) => {
    const r = await session.executeOne(plan(a));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(sent(), 1);
  });
  // and a third provider alone at the floor never decides: A and C stay behind and B is the only one at N + 1
  await withQuorumSession({ heads: { a: N, b: N + 1n, c: N }, hook: (host, body, _n, ctl) => (host === HOST_C && isLatest(body) && ctl.latest[host] >= 2 ? new Promise(() => {}) : null) }, async ({ session, a, sent }) => {
    const r = await session.executeOne(plan(a));
    assert.equal(r.outcome, "STALE_HEAD", JSON.stringify(r));
    assert.equal(sent(), 0);
  });
});

// Codex review of 216a7ee9: a new poll needs a full HEAD_CATCH_UP_POLL_MS, but a read already in flight must still be
// collected right up to the deadline. B is at the floor; A's first catch-up read answers N + 1 just before the cap.
test("r3 review 2: a catch-up answer landing just before the cap is still taken (sent), and one landing after it is not", async () => {
  const CAP = 270;
  const landAt = (offsetMs) => {
    let first = null;
    return (host, body, node, ctl) => {
      if (host !== HOST_A || !isLatest(body)) return null;
      if (ctl.latest[host] === 1) { first = performance.now(); return null; }
      const due = first + offsetMs - performance.now();
      return new Promise((r) => setTimeout(() => { node.state.headNumber = N + 1n; r(null); }, Math.max(0, due)));
    };
  };
  await withQuorumSession({ heads: { a: N, b: N + 1n }, hook: landAt(CAP - 18), deps: { headCatchUpMs: CAP } }, async ({ session, a, sent }) => {
    const t0 = performance.now();
    const r = await session.executeOne(plan(a));
    assert.equal(r.outcome, "BROADCAST", `${JSON.stringify(r)} after ${performance.now() - t0} ms`);
    assert.equal(sent(), 1);
  });
  await withQuorumSession({ heads: { a: N, b: N + 1n }, hook: landAt(CAP + 150), deps: { headCatchUpMs: CAP } }, async ({ session, a, sent }) => {
    const t0 = performance.now();
    const r = await session.executeOne(plan(a));
    const ms = performance.now() - t0;
    assert.equal(r.outcome, "STALE_HEAD", JSON.stringify(r));
    assert.equal(sent(), 0);
    assert.ok(ms < CAP + 100, `still refused within the cap: ${ms} ms`);
  });
});

// Codex review of 1b93d723: a reply OBSERVED after the catch-up deadline (a late timer, an event-loop stall) must
// never be accepted. Deterministic: the injected monotonic clock jumps past the deadline just before A's caught-up
// reply is delivered; on 1b93d723 the wake handler accepted it and signed.
test("r3 review 3: a catch-up reply observed after the deadline is never accepted (deterministic clock), nothing signed", async () => {
  const CAP = 200;
  let skew = 0;
  const monoNow = () => performance.now() + skew;
  const hook = (host, body, node, ctl) => {
    if (host !== HOST_A || !isLatest(body) || ctl.latest[host] < 2) return null;
    return new Promise((r) => setTimeout(() => { node.state.headNumber = N + 1n; skew += CAP + 50; r(null); }, 5));
  };
  await withQuorumSession({ heads: { a: N, b: N + 1n }, hook, deps: { headCatchUpMs: CAP, monoNow } }, async ({ session, a, sent }) => {
    const r = await session.executeOne(plan(a));
    assert.equal(r.outcome, "STALE_HEAD", JSON.stringify(r));
    assert.match(r.reason, /^HEAD_BEHIND_PLAN: /);
    assert.equal(sent(), 0);
  });
  // control: the same reply observed before the deadline (no clock jump) is accepted
  const onTime = (host, body, node, ctl) => (host === HOST_A && isLatest(body) && ctl.latest[host] >= 2 ? new Promise((r) => setTimeout(() => { node.state.headNumber = N + 1n; r(null); }, 5)) : null);
  await withQuorumSession({ heads: { a: N, b: N + 1n }, hook: onTime, deps: { headCatchUpMs: CAP } }, async ({ session, a, sent }) => {
    const r = await session.executeOne(plan(a));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.equal(sent(), 1);
  });
});

// Codex review of 499883fe: the deadline was checked once before the launch loop, so a synchronous stall while sending
// A's re-read let C's re-read start after the deadline. The injected clock jumps past the deadline while A's re-read
// is being sent; C must never be asked again.
test("r3 review 4: no catch-up read is launched after the deadline, even when sending an earlier one stalls", async () => {
  const CAP = 200;
  let skew = 0;
  const monoNow = () => performance.now() + skew;
  const hook = (host, body, _node, ctl) => {
    if (host === HOST_A && isLatest(body) && ctl.latest[host] === 2) skew += CAP + 50; // stall while A's re-read is sent
    return null;
  };
  await withQuorumSession({ heads: { a: N, b: N + 1n, c: N }, hook, deps: { headCatchUpMs: CAP, monoNow } }, async ({ session, a, ctl, sent }) => {
    const r = await session.executeOne(plan(a));
    assert.equal(r.outcome, "STALE_HEAD", JSON.stringify(r));
    assert.equal(sent(), 0);
    assert.equal(ctl.latest[HOST_A], 2, "A's re-read was sent before the deadline");
    assert.equal(ctl.latest[HOST_C], 1, `C was never asked after the deadline: ${JSON.stringify(ctl.latest)}`);
  });
});

test("r3 headCatchUpMs is validated (an integer in 0..2000)", async () => {
  for (const bad of [-1, 2_001, 1.5, "300"]) {
    await assert.rejects(withQuorumSession({ heads: { a: N, b: N }, deps: { headCatchUpMs: bad } }, async () => {}), /headCatchUpMs must be an integer in 0\.\.2000/);
  }
});

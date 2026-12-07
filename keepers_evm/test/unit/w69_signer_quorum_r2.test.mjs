/**
 * W69 round 2 (lane-b, OpenAI review of #827 at 4a412ebd): with the signer's opt-in quorum (deps.quorumProviders 2), the
 * OP Stack L1 fee was read from the primary endpoint only. A Base session whose primary quoted a low L1 fee signed a
 * plan the other provider's fee made a net loss. Now both GasPriceOracle views are asked of every endpoint that
 * confirmed the simulation (one parallel round) and must be the same on 2 distinct providers.
 * The repro fails on 4a412ebd (BROADCAST) and passes here. Offline: in-memory chains, throwaway test keys.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";
import { GWEI, RPC_URL, RPC_URL_B, SEQUENCER_URL, armedEnv, createMockEvm, tempDir, word, wordAddr, writeKeyFile } from "./live_harness.mjs";

const ETH = 10n ** 18n;
const TARGET = "0x0000000000000000000000000000000000009001";
const CALLS = { TESTBOT_ALLOWED_CALLS_JSON: JSON.stringify([{ to: TARGET, selector: S.POLICY_SELECTORS.pegKeeperUpdate, maxValueWei: "0" }]) };
const KEEPER_BASE = { TESTBOT_MAX_FEE_GWEI_8453: "1", TESTBOT_MAX_PRIORITY_GWEI_8453: "50", TESTBOT_MAX_TX_COST_ETH_8453: "0.05" };
const LOW = 10n ** 12n; // 0.000001 ETH
const HIGH = 13n * ETH / 1_000n; // 0.013 ETH: more than the plan's 0.012 ETH of profit

/** One Base chain served by two providers (rpc.live.invalid, rpc2.live.invalid) that may quote different L1 fees. */
const rollup = (l1FeeUpperBoundWei) => createMockEvm({ chainId: 8453, baseFeeWei: GWEI / 100n, l1FeeUpperBoundWei, onCall: () => ({ result: `0x${word(1n)}` }) });

async function withQuorumSession(feeA, feeB, fn) {
  const dir = tempDir("apex-w69-quorum-r2-");
  const a = rollup(feeA);
  const b = rollup(feeB);
  const second = new URL(RPC_URL_B).host;
  const fetchImpl = (url, init) => (new URL(url).host === second ? b.fetchImpl(String(url).replace(second, new URL(RPC_URL).host), init) : a.fetchImpl(url, init));
  try {
    const env = armedEnv("TESTBOT", {
      keyFile: writeKeyFile(dir), chainId: 8453,
      extra: { ...CALLS, ...KEEPER_BASE, TESTBOT_SUBMIT_MODE_8453: "sequencer", TESTBOT_SEQUENCER_URLS_8453: SEQUENCER_URL, TESTBOT_LIVE_RPC_URLS_8453: `${RPC_URL},${RPC_URL_B}` },
    });
    const spec = { botId: "testbot", prefix: "TESTBOT", armedKey: "TESTBOT_LIVE_ARMED", defaultChainIds: [1], requiresV3: () => false, maxFeeCapsBaseOnly: true };
    const config = S.resolveLiveArming(env, spec).config;
    const session = await S.openEvmLiveSession({
      config, env, stateDir: path.join(dir, "state"),
      deps: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [], quorumProviders: 2, providerKeyOf: (u) => new URL(u).host },
    });
    try {
      await fn({ session, a, b });
    } finally {
      session.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

const plan = (mock) => ({
  id: "p", source: "test", chainId: 8453, kind: "EOA", to: TARGET,
  data: `${S.POLICY_SELECTORS.pegKeeperUpdate}${wordAddr(mock.signer.address)}`, value: 0n, expectedProfitWei: 12n * ETH / 1_000n,
});

test("round 2 #827 L1 fee: a low OP Stack L1 fee quoted by the primary alone is refused (L1_FEE_PROVIDER_DISAGREEMENT); nothing is signed", async () => {
  await withQuorumSession(LOW, HIGH, async ({ session, a, b }) => {
    const r = await session.executeOne(plan(a));
    assert.equal(r.outcome, "L1_FEE_UNAVAILABLE", JSON.stringify(r));
    assert.match(r.reason, /^L1_FEE_PROVIDER_DISAGREEMENT: /);
    assert.equal(a.state.sequencerLog.length, 0, "nothing left the process");
    assert.ok(b.state.l1FeeLog.length > 0, "the second provider was asked for the fee");
  });
});

test("round 2 #827 L1 fee: two providers quoting the same fee decide it, both asked (low fee signs, high fee is a net loss)", async () => {
  await withQuorumSession(LOW, LOW, async ({ session, a, b }) => {
    const r = await session.executeOne(plan(a));
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    assert.deepEqual([a.state.l1FeeLog.length > 0, b.state.l1FeeLog.length > 0], [true, true]);
  });
  await withQuorumSession(HIGH, HIGH, async ({ session, a }) => {
    const r = await session.executeOne(plan(a));
    assert.equal(r.outcome, "UNPROFITABLE", JSON.stringify(r));
    assert.equal(a.state.sequencerLog.length, 0);
  });
});

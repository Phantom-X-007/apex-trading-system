// W69 (Lane B) #814 follow-up: openPinnedQuorumSession pins the LOWEST quorum head. With one honest provider one block
// behind on 12 s Ethereum blocks, the per-head 15 s age bound refused ~79% of cycles (cross-vendor review of #814).
// A head is now admitted while no older than maxHeadAgeMs + maxHeadSpreadBlocks block times, and the NEWEST admitted
// head must still meet maxHeadAgeMs, so uniformly stale providers are refused exactly as before.
import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { decodeAggregate3Calls, encodeAggregate3Result, hexWords, MC3, MULTICALL3, quantity } from "../../../tests/node/live_input_attack_sim.mjs";
import { CHAIN_BLOCK_TIME_MS, openPinnedQuorumSession } from "../../univ4_hook_live_feed.mjs";

const NOW_S = 1_800_000_000n;
const NOW_MS = Number(NOW_S * 1000n);
const hashOf = (n) => `0x${BigInt(n).toString(16).padStart(64, "c")}`;

/** A chain whose block n has timestamp tsOf(n); each provider reports its own latest block and serves any block by hash. */
function world({ chainId = 1, tsOf }) {
  const blk = (n) => ({ number: quantity(n), hash: hashOf(n), timestamp: quantity(tsOf(n)), baseFeePerGas: quantity(7n) });
  const provider = (latest) => ({
    async call(method, params = []) {
      if (method === "eth_chainId") return quantity(chainId);
      if (method === "eth_getBlockByNumber") return params[0] === "latest" ? blk(latest) : (BigInt(params[0]) <= latest ? blk(BigInt(params[0])) : null);
      if (method === "eth_call") {
        const [tx, tag] = params;
        let n = null;
        for (let k = latest; k > latest - 16n; k--) if (hashOf(k) === tag.blockHash) n = k;
        if (n === null) throw Object.assign(new Error("header not found"), { code: -32000 });
        const hdr = {
          [MC3.getChainId]: hexWords(BigInt(chainId)), [MC3.getBlockNumber]: hexWords(n),
          [MC3.getCurrentBlockTimestamp]: hexWords(tsOf(n)), [MC3.getBasefee]: hexWords(7n),
        };
        return encodeAggregate3Result(decodeAggregate3Calls(tx.data).map((c) => (c.target === MULTICALL3 && hdr[c.callData]
          ? { success: true, returnData: hdr[c.callData] } : { success: true, returnData: hexWords(42n) })));
      }
      throw new Error(`unexpected ${method}`);
    },
  });
  return { provider };
}

async function cycle({ chainId = 1, latestA, latestB, tsOf, maxHeadSpreadBlocks = 2n }) {
  const w = world({ chainId, tsOf });
  try {
    const s = await openPinnedQuorumSession({
      providers: [w.provider(latestA), w.provider(latestB)], chainId, quorum: 2, maxHeadAgeMs: 15_000n, maxHeadSpreadBlocks,
      ns: "T", nowMs: NOW_MS,
    });
    const r = await s.readBatch([{ target: MULTICALL3, allowFailure: true, callData: MC3.getBlockNumber }]);
    return { ok: true, pin: s.pin.number, attested: r.attested.number };
  } catch (err) {
    return { ok: false, code: err.code ?? err.message };
  }
}

describe("#814 follow-up: one honest provider a block behind is not refused", () => {
  it("Ethereum, provider B one block behind, at every phase of the 12 s block: 0 refusals, pinned at B's block", async () => {
    const refusals = [];
    for (let phaseS = 0n; phaseS < 12n; phaseS++) {
      const N = 100n;
      const tsOf = (n) => NOW_S - phaseS - (N - n) * 12n; // block N is phaseS old, N-1 is phaseS + 12 old
      for (const [latestA, latestB] of [[N, N - 1n], [N - 1n, N]]) {
        const res = await cycle({ latestA, latestB, tsOf });
        if (!res.ok) refusals.push(`${phaseS}s:${res.code}`);
        else assert.deepEqual([res.pin, res.attested], [N - 1n, N - 1n]);
      }
    }
    assert.deepEqual(refusals, []);
  });

  it("uniformly stale providers are still refused (newest head older than maxHeadAgeMs)", async () => {
    const N = 100n;
    const tsOf = (n) => NOW_S - 20n - (N - n) * 12n; // newest head 20 s old
    assert.deepEqual(await cycle({ latestA: N, latestB: N, tsOf }), { ok: false, code: "T_STALE_HEAD" });
    assert.deepEqual(await cycle({ latestA: N, latestB: N - 1n, tsOf }), { ok: false, code: "T_STALE_HEAD" });
  });

  it("a head beyond the allowed spread is still refused, and with spread 0 the bound is unchanged", async () => {
    const N = 100n;
    const tsOf = (n) => NOW_S - 5n - (N - n) * 12n;
    // B three blocks behind (41 s old) is past 15 s + 2 x 12 s: not admitted -> quorum unmet as stale
    assert.deepEqual(await cycle({ latestA: N, latestB: N - 3n, tsOf }), { ok: false, code: "T_STALE_HEAD" });
    // spread 0: B one block behind (17 s) is refused exactly as before the change
    assert.deepEqual(await cycle({ latestA: N, latestB: N - 1n, tsOf, maxHeadSpreadBlocks: 0n }), { ok: false, code: "T_STALE_HEAD" });
  });

  it("a chain with no known block time keeps the original per-head bound", async () => {
    assert.equal(CHAIN_BLOCK_TIME_MS[31337], undefined);
    const N = 100n;
    const tsOf = (n) => NOW_S - 5n - (N - n) * 12n; // B is 17 s old
    assert.deepEqual(await cycle({ chainId: 31337, latestA: N, latestB: N - 1n, tsOf }), { ok: false, code: "T_STALE_HEAD" });
  });

  it("a liar's fresh head cannot admit data older than the widened bound", async () => {
    const N = 100n;
    // honest B's head is 45 s old (beyond 15 + 24); A (liar) claims N+2 fresh: B is not admitted -> refused
    const tsOf = (n) => (n >= N + 1n ? NOW_S - 1n : NOW_S - 45n - (N - n) * 12n);
    const res = await cycle({ latestA: N + 2n, latestB: N, tsOf });
    assert.equal(res.ok, false);
    assert.equal(res.code, "T_STALE_HEAD");
  });
});

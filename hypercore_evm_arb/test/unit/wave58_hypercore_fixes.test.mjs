// Wave 58 PR-A1 — HyperCore precompile map, 0x809 L1-block sanity, live HYPE price, read-only balance probe.
import { describe, it } from "node:test";
import assert from "node:assert/strict";

import {
  PRECOMPILE_ADDRESSES,
  checkL1BlockNumberSanity,
  decodeL1BlockNumber,
  encodeL1BlockNumberCall,
  readCoreAndPoolsSnapshot,
} from "../../precompile_reader.mjs";
import { DEFAULT_CORE_ASSETS, DEFAULT_HYPEREVM_POOLS } from "../../dislocation_scanner.mjs";
import { createSampleRpc, probeOperatorBalance, resolveLiveHypeUsdMicro } from "../../hypercore_arb_runner.mjs";
import { abiEncode } from "../../rpc_safety.mjs";

const WAD = 10n ** 18n;

describe("Wave 58 HyperCore precompile fixes", () => {
  it("maps 0x806 markPx / 0x807 oraclePx / 0x808 spotPx / 0x809 l1BlockNumber / 0x80e bbo", () => {
    assert.equal(PRECOMPILE_ADDRESSES.markPx.slice(-3), "806");
    assert.equal(PRECOMPILE_ADDRESSES.oraclePx.slice(-3), "807");
    assert.equal(PRECOMPILE_ADDRESSES.spotPx.slice(-3), "808");
    assert.equal(PRECOMPILE_ADDRESSES.l1BlockNumber.slice(-3), "809");
    assert.equal(PRECOMPILE_ADDRESSES.bbo.slice(-3), "80e");
    assert.equal(encodeL1BlockNumberCall().callData, "0x");
  });

  it("L1 block sanity fails closed on zero / regressed blocks", () => {
    assert.equal(decodeL1BlockNumber(abiEncode(["uint64"], [0n])).ok, false);
    assert.equal(decodeL1BlockNumber(abiEncode(["uint64"], [42n])).l1BlockNumber, 42n);
    assert.equal(checkL1BlockNumberSanity({ l1BlockNumber: 100n, prevL1BlockNumber: 99n }).ok, true);
    assert.equal(checkL1BlockNumberSanity({ l1BlockNumber: 98n, prevL1BlockNumber: 99n }).reason, "L1_BLOCK_REGRESSED");
    assert.equal(checkL1BlockNumberSanity({ l1BlockNumber: null }).reason, "L1_BLOCK_UNAVAILABLE");
  });

  it("snapshot reads 0x809 and a regressed L1 block fails every core price closed", async () => {
    const rpc = createSampleRpc({ nowMs: 1_764_220_000_000 });
    const ok = await readCoreAndPoolsSnapshot(rpc, { assets: DEFAULT_CORE_ASSETS, pools: DEFAULT_HYPEREVM_POOLS, readL1BlockNumber: true });
    assert.equal(ok.l1BlockOk, true);
    assert.ok(ok.l1BlockNumber > 0n);
    assert.equal(ok.coreAssets["WHYPE/USDC"].ok, true);
    const bad = await readCoreAndPoolsSnapshot(rpc, {
      assets: DEFAULT_CORE_ASSETS,
      pools: [],
      readL1BlockNumber: true,
      prevL1BlockNumber: ok.l1BlockNumber + 1n,
    });
    assert.equal(bad.l1BlockOk, false);
    assert.equal(bad.coreAssets["WHYPE/USDC"].ok, false);
    assert.ok(bad.coreAssets["WHYPE/USDC"].errors.includes("l1BlockNumber:L1_BLOCK_REGRESSED"));
  });

  it("resolves the live HYPE price from coreAssets['WHYPE/USDC'] (never a static $25)", async () => {
    const rpc = createSampleRpc({ nowMs: 1_764_220_000_000 });
    const snap = await readCoreAndPoolsSnapshot(rpc, { assets: DEFAULT_CORE_ASSETS, pools: [] });
    const p = resolveLiveHypeUsdMicro(snap);
    assert.equal(p.source, "WHYPE/USDC:CORE_BBO_MID");
    assert.equal(p.hypeUsdMicro, (snap.coreAssets["WHYPE/USDC"].bboMidWad * 1_000_000n) / WAD);
    assert.notEqual(p.hypeUsdMicro, 25_000_000n);
    assert.deepEqual(resolveLiveHypeUsdMicro({ coreAssets: {} }), { hypeUsdMicro: null, source: "UNAVAILABLE" });
  });

  it("read-only operator balance probe (Multicall3 getEthBalance) never throws", async () => {
    const rpc = createSampleRpc({ nowMs: 1_764_220_000_000, sampleOperatorBalanceWei: 7n * WAD });
    const op = `0x${"ab".repeat(20)}`;
    const b = await probeOperatorBalance(rpc, { operatorAddress: op });
    assert.equal(b.ok, true);
    assert.equal(b.operatorBalanceWei, 7n * WAD);
    assert.equal(b.nativeBalanceBase, 7n * WAD);
    const none = await probeOperatorBalance(rpc, { operatorAddress: null });
    assert.equal(none.reason, "OPERATOR_ADDRESS_NOT_CONFIGURED");
    const down = await probeOperatorBalance({ call: async () => { throw new Error("down"); } }, { operatorAddress: op });
    assert.equal(down.ok, false);
  });
});

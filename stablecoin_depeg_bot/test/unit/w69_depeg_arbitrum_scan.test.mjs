/**
 * W69 PR #750 review (P1): Arbitrum One (42161) was unlocked only in the post-scan fee gates; the production entry point
 * never scanned it (no SUPPORTED_CHAINS entry, no STABLE_DEPEG_ARBITRUM_RPC_URLS, Ethereum gas defaults for a static
 * Arbitrum spec) and an onChain pool was hydrated from whatever RPC sat under its chainName. Offline fixtures only: a
 * mock JSON-RPC answers every read, the signed transaction goes to a mock sequencer, nothing touches a real network.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { l1FeeModelOf } from "../../../keepers_evm/evm_live_signer.mjs";
import { RPC_URL, SEQUENCER_URL, armedEnv, createMockEvm as createMockEvmAt, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { twoSignerHosts } from "./two_provider_fixture.mjs";
import { depegLiveSpec, depegRouteTokenAddresses } from "../../depeg_live_plans.mjs";
import { buildConfig, main } from "../../depeg_runner.mjs";
import { SUPPORTED_CHAINS, evaluatePsmDexArb, scanStableDepegs } from "../../psm_depeg_scanner.mjs";
import {
  FN_BALANCE_OF, FN_DECIMALS, FN_FEE, FN_LIQUIDITY, FN_PSM_TIN, FN_PSM_TOUT, FN_SLOT0, MULTICALL3_ADDRESS, abiDecode, abiEncode,
  isqrt, makeFailoverRpc, selector,
} from "../../rpc_safety.mjs";

const WAD = 10n ** 18n;
const NOW = 1_800_000_000_000; // the mock head's timestamp (1_800_000_000 s): the hydrated pools are fresh
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe8e8);
const PROVIDER = A(0xaa);
const ROUTER = A(0x33);
const VAULT = A(0x31); // USDS-like 18-decimal stable
const PSM = A(0xb5);
const POOL = A(0xc7);
const USDC = A(0xdc); // 6-decimal gem

const psmCfg = { address: PSM, gemAddress: USDC, pocketAddress: A(0xc0), gemDecimals: 6, mintCapRemainingUsdMicro: "0" };
const arbPool = (over = {}) => ({
  opportunityId: "arbitrum-usds-usdc", routeKind: "PSM_DEX_ARB", chainName: "arbitrum", chainId: 42161, pair: "USDS/USDC",
  protocolStable: "USDS", reserveGem: "USDC", onChain: true, psm: psmCfg, dex: { kind: "clmm_1bp", poolAddress: POOL, stableIsToken0: false },
  ...over,
});

function decodeSignedV3MinProfit(data) {
  const sel = data.slice(0, 10);
  if (sel === E.V3_SELECTORS.executeFlashSteps) {
    return E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
  }
  throw new Error(`unexpected selector ${sel}`);
}

/** Executor probe (InsufficientProfit(actual) above `actual`) + Multicall3 pool reads: USDS at 0.9962 USDC on a CLMM. */
function onChainCalls({ actual }) {
  const sqrtP = isqrt(((1n << 192n) * 10n ** 12n * 10_000n) / 9_962n);
  return ({ to, data }) => {
    if (to === EXECUTOR.toLowerCase()) {
      const minProfit = decodeSignedV3MinProfit(data);
      return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
    }
    if (to !== MULTICALL3_ADDRESS) return null;
    const [calls] = abiDecode([{ array: { tuple: ["address", "bool", "bytes"] } }], `0x${data.slice(10)}`);
    const out = calls.map(([target, , cd]) => {
      const sel = cd.slice(0, 10).toLowerCase();
      const t = target.toLowerCase();
      if (sel === FN_PSM_TIN.selector || sel === FN_PSM_TOUT.selector) return [true, abiEncode(["uint256"], [0n])];
      if (sel === FN_BALANCE_OF.selector) return [true, abiEncode(["uint256"], [1_500_000n * 1_000_000n])];
      if (sel === FN_SLOT0.selector) return [true, abiEncode(["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"], [sqrtP, 0n, 0n, 0n, 0n, 0n, true])];
      if (sel === FN_LIQUIDITY.selector) return [true, abiEncode(["uint128"], [120_000_000n * 10n ** 12n])];
      if (sel === FN_FEE.selector) return [true, abiEncode(["uint24"], [500n])];
      if (sel === FN_DECIMALS.selector) return [true, abiEncode(["uint8"], [t === USDC ? 6n : 18n])];
      if (sel === selector("token0()")) return [true, abiEncode(["address"], [USDC])];
      if (sel === selector("token1()")) return [true, abiEncode(["address"], [VAULT])];
      return [false, "0x"];
    });
    return { result: abiEncode([{ array: { tuple: ["bool", "bytes"] } }], [out]) };
  };
}

const flashRoute = (chainId) => ({
  chainId,
  path: "FLASH_STEPS",
  profitToken: USDC,
  profitTokenDecimals: 6,
  profitTokenPriceUsd: "1",
  minProfit: "1",
  flashUsdMicroToRaw: "1",
  flash: { kind: "MORPHO", provider: PROVIDER, loanToken: USDC, amount: "FROM_PLAN" },
  steps: [
    { kind: "uniV3ExactInputSingle", router: ROUTER, tokenIn: USDC, tokenOut: VAULT, fee: 100, recipient: "$EXECUTOR" },
    { kind: "erc4626Redeem", vault: VAULT, asset: USDC, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
  ],
});

describe("Arbitrum One (42161) is a scanned chain, wired like the others", () => {
  it("SUPPORTED_CHAINS.arbitrum: chain 42161, the signer prices it as IN_GAS, Arbitrum gas defaults (not Ethereum's)", () => {
    const arb = SUPPORTED_CHAINS.arbitrum;
    assert.equal(arb.chainId, 42161);
    assert.equal(l1FeeModelOf(arb.chainId), "IN_GAS");
    assert.equal(arb.defaultBaseFeeWei, 20_000_000n, "0.02 gwei: twice the ArbOS 0.01 gwei minimum");
    assert.ok(arb.defaultBaseFeeWei < SUPPORTED_CHAINS.ethereum.defaultBaseFeeWei / 100n);
    // every chain name maps to its own chain id: the POOL_CHAIN_MISMATCH check depends on it
    assert.equal(new Set(Object.values(SUPPORTED_CHAINS).map((c) => c.chainId)).size, Object.keys(SUPPORTED_CHAINS).length);
    for (const [name, meta] of Object.entries(SUPPORTED_CHAINS)) assert.equal(meta.chainName, name);
  });

  it("buildConfig reads STABLE_DEPEG_ARBITRUM_RPC_URLS / _WS_URLS; the live signer falls back to the same RPC list", () => {
    const dir = tempDir();
    try {
      const env = { STABLE_DEPEG_ARBITRUM_RPC_URLS: "https://arb.example.invalid", STABLE_DEPEG_ARBITRUM_WS_URLS: "wss://arb.example.invalid/ws" };
      const cfg = buildConfig(env, { stateDir: dir });
      assert.deepEqual(cfg.chainRpcUrls.arbitrum, ["https://arb.example.invalid"]);
      assert.deepEqual(cfg.chainWsUrls.arbitrum, ["wss://arb.example.invalid/ws"]);
      assert.deepEqual(depegLiveSpec(env).fallbackRpcUrls(42161), ["https://arb.example.invalid"]);
      // the generic list stays Ethereum-only: it never reaches Arbitrum
      assert.deepEqual(buildConfig({ STABLE_DEPEG_RPC_URLS: "https://eth.example.invalid" }, { stateDir: dir }).chainRpcUrls.arbitrum, []);
      assert.deepEqual(depegLiveSpec({ STABLE_DEPEG_RPC_URLS: "https://eth.example.invalid" }).fallbackRpcUrls(42161), []);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("a static Arbitrum spec is priced with Arbitrum gas (~$0.08), not Ethereum's ($16.38), and stays ACTIONABLE", () => {
    const spec = (chainName, chainId) => ({
      opportunityId: `${chainName}-static`, routeKind: "PSM_DEX_ARB", chainName, chainId, pair: "USDS/USDC", protocolStable: "USDS",
      reserveGem: "USDC", timestampMs: NOW - 1000, minFlashUsdMicro: 5_000_000_000n, maxFlashUsdMicro: 10_000_000_000n,
      psm: { protocol: "SKY_LITE_PSM", tinBps: 0n, toutBps: 0n, reserveAvailableUsdMicro: 100_000_000_000n, redeemCapRemainingUsdMicro: 100_000_000_000n, mintCapRemainingUsdMicro: 0n, frozen: false },
      dex: { kind: "clmm_1bp", priceStableInGemWad: 998_900_000_000_000_000n, activeLiquidityWad: 500_000_000n * WAD, feePips: 100n },
    });
    const arb = evaluatePsmDexArb(spec("arbitrum", 42161), {}, NOW);
    // 1.2M gas x 0.02 gwei x $3,200 = $0.0768
    assert.equal(arb.diagnostics.gasCostUsdMicro, 76_800n);
    assert.equal(arb.status, "ACTIONABLE", `${arb.status} ${arb.skipReason}`);
    const eth = evaluatePsmDexArb(spec("ethereum", 1), {}, NOW);
    assert.ok(eth.diagnostics.gasCostUsdMicro > 100n * arb.diagnostics.gasCostUsdMicro);
  });
});

describe("POOL_CHAIN_MISMATCH: an onChain pool is hydrated only from an RPC on its own chain", () => {
  const scanWith = (rpcByChain, opp) => scanStableDepegs({ rpcByChain, opportunities: [opp], nowMs: NOW, cfg: { env: { APEX_NAPI_DISABLE: "1" } } });

  it("a Base RPC (pinned 8453) under a 42161 pool is refused before evaluation", async () => {
    const baseMock = createMockEvm({ chainId: 8453, executor: EXECUTOR, onCall: onChainCalls({ actual: 25_000_000n }) });
    const baseRpc = makeFailoverRpc([RPC_URL], { expectChainId: 8453, fetchImpl: baseMock.fetchImpl });
    assert.equal(baseRpc.chainId, 8453);
    const res = await scanWith(new Map([["arbitrum", baseRpc]]), arbPool());
    assert.equal(res.results[0].status, "ERROR");
    assert.equal(res.results[0].skipReason, "POOL_CHAIN_MISMATCH");
    assert.equal(res.plans.length, 0);
  });

  it("an unpinned client is asked eth_chainId: Base (0x2105) under a 42161 pool is refused, Arbitrum passes", async () => {
    const baseMock = createMockEvm({ chainId: 8453, executor: EXECUTOR, onCall: onChainCalls({ actual: 25_000_000n }) });
    const unpinnedBase = makeFailoverRpc([RPC_URL], { fetchImpl: baseMock.fetchImpl });
    assert.equal(unpinnedBase.chainId, undefined);
    const bad = await scanWith(new Map([["arbitrum", unpinnedBase]]), arbPool());
    assert.equal(bad.results[0].skipReason, "POOL_CHAIN_MISMATCH");
    assert.ok(baseMock.state.readLog.includes("eth_chainId"));

    const arbMock = createMockEvm({ chainId: 42161, executor: EXECUTOR, baseFeeWei: 10_000_000n, onCall: onChainCalls({ actual: 25_000_000n }) });
    const ok = await scanWith(new Map([["arbitrum", makeFailoverRpc([RPC_URL], { fetchImpl: arbMock.fetchImpl })]]), arbPool());
    assert.equal(ok.results[0].status, "ACTIONABLE", `${ok.results[0].status} ${ok.results[0].skipReason} ${ok.results[0].error ?? ""}`);
    assert.equal(arbMock.state.readLog.filter((m) => m === "eth_chainId").length, 1);
  });

  it("a pool whose chainId is not its chainName's chain is refused, whatever RPC sits under that name", async () => {
    const arbMock = createMockEvm({ chainId: 42161, executor: EXECUTOR, onCall: onChainCalls({ actual: 25_000_000n }) });
    const arbRpc = makeFailoverRpc([RPC_URL], { expectChainId: 42161, fetchImpl: arbMock.fetchImpl });
    const res = await scanWith(new Map([["base", arbRpc]]), arbPool({ chainName: "base" }));
    assert.equal(res.results[0].skipReason, "POOL_CHAIN_MISMATCH");
    assert.equal(arbMock.state.readLog.length, 0, "refused before any read");
  });
});

describe("armed main(['--once']) on Arbitrum 42161 scans, plans and broadcasts once (IN_GAS, no OP oracle)", () => {
  async function runMainOnce({ rpcAnswersChainId = 42161 } = {}) {
    const dir = tempDir();
    try {
      const mock = createMockEvm({ chainId: 42161, executor: EXECUTOR, baseFeeWei: 10_000_000n, estimateGas: 1_200_000n, onCall: onChainCalls({ actual: 25_000_000n }) });
      // the scan RPC is a separate mock so a wrong-chain scan endpoint can be modelled without touching the signer's
      const scanMock = rpcAnswersChainId === 42161
        ? mock
        : createMockEvm({ chainId: rpcAnswersChainId, executor: EXECUTOR, baseFeeWei: 10_000_000n, onCall: onChainCalls({ actual: 25_000_000n }) });
      // W69: two scan providers (the armed preflight refuses one); both are the same mock chain
      const scanFetch = async (url, init) => scanMock.fetchImpl(url.replace(/arb-scan2?\.live\.invalid/, "rpc.live.invalid"), init);
      const keyFile = writeKeyFile(dir);
      const poolsFile = path.join(dir, "pools.json");
      fs.writeFileSync(poolsFile, JSON.stringify([arbPool()]));
      const route = flashRoute(42161);
      const env = {
        ...armedEnv("STABLE_DEPEG", {
          keyFile,
          chainId: 42161,
          executor: EXECUTOR,
          extra: {
            ...twoSignerHosts(42161),
            STABLE_DEPEG_ARBITRUM_RPC_URLS: "https://arb-scan.live.invalid/v2/key,https://arb-scan2.live.invalid/v2/key",
            STABLE_DEPEG_SUBMIT_MODE_42161: "sequencer",
            STABLE_DEPEG_SEQUENCER_URLS_42161: SEQUENCER_URL,
            STABLE_DEPEG_NATIVE_USD: "3000",
            STABLE_DEPEG_POOLS_FILE: poolsFile,
            STABLE_DEPEG_STATE_DIR: path.join(dir, "state"),
            STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify({ 42161: [...depegRouteTokenAddresses(route, { executor: EXECUTOR })] }),
            STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify({ "arbitrum-usds-usdc": route }),
          },
        }),
      };
      let out = "";
      const code = await main(["--once"], {
        env,
        loadDotenv: false,
        now: () => NOW,
        fetchImpl: scanFetch,
        stdout: { write: (s) => { out += s; } },
        live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] },
      });
      const status = JSON.parse(fs.readFileSync(path.join(dir, "state", "keeper_status.json"), "utf8"));
      return { code, out, status, mock, scanMock };
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }

  it("the Arbitrum pool is read from STABLE_DEPEG_ARBITRUM_RPC_URLS, planned and broadcast once to the sequencer", async () => {
    const { code, out, status, mock } = await runMainOnce();
    assert.equal(code, 0, out);
    assert.match(out, /LIVE ARMED/);
    const r = status.scanner.results?.[0];
    assert.equal(status.scanner.summary.actionable, 1, JSON.stringify(r ?? status.scanner));
    assert.equal(status.liveExecution.planned, 1, JSON.stringify(status.liveExecution));
    assert.equal(status.liveExecution.broadcast, 1, JSON.stringify(status.liveExecution));
    assert.equal(mock.state.sequencerLog.length, 1);
    assert.equal(mock.state.relayLog.length, 0);
    assert.equal(BigInt(mock.state.sequencerLog[0].tx.chainId), 42161n);
    // IN_GAS: the parent-chain fee is inside eth_estimateGas; the OP-Stack oracle is never read
    assert.equal(mock.state.l1FeeLog.length, 0);
    assert.ok(mock.state.readLog.includes("eth_chainId"), "the scan RPC was verified to answer 42161");
  });

  it("an Arbitrum scan RPC that answers Base (8453) hydrates nothing and sends nothing", async () => {
    const { code, status, mock, scanMock } = await runMainOnce({ rpcAnswersChainId: 8453 });
    assert.equal(code, 0);
    assert.equal(status.scanner.summary.actionable, 0);
    assert.equal(status.liveExecution?.broadcast ?? 0, 0);
    assert.equal(mock.state.sequencerLog.length, 0);
    assert.ok(!scanMock.state.readLog.includes("eth_call"), "no pool read from the wrong chain");
  });
});

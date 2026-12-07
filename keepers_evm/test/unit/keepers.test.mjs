import test from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import {
  BPS,
  ERROR_STRING_SELECTOR,
  GWEI,
  MAX_UINT256,
  MULTICALL3_ADDRESS,
  MULTICALL3_AGGREGATE3_SELECTOR,
  PANIC_UINT256_SELECTOR,
  RAD,
  RAY,
  WAD,
  createKeeperBreaker,
  decodeAddressAt,
  decodeAggregate3,
  decodeBoolAt,
  decodeBytes32At,
  decodeRevertReason,
  decodeUint256At,
  encodeAggregate3,
  encodeCall,
  encodeDynamicBytes,
  formatBigIntDecimal,
  makeEvmRpc,
  makeFailoverEvmRpc,
  padAddress,
  padBool,
  padBytes32,
  padUint256,
  parseDecimalToBigInt,
  redactUrl,
  stringToBytes32Hex,
} from "../../evm_rpc.mjs";
import {
  PEG_KEEPER_SELECTORS,
  encodePegKeeperUpdate,
  evaluatePegKeeperOpportunity,
  scanPegKeepersV2,
} from "../../pegkeeper_v2.mjs";
import {
  SKY_SELECTORS,
  computeKickBountyRad,
  encodeClipperRedo,
  encodeDogBark,
  evaluateClipperRedo,
  evaluateSkyBark,
  scanSkyBarkRedo,
} from "../../sky_bark_redo.mjs";
import {
  AVANTIS_SELECTORS,
  BASE_CHAIN_ID,
  BASE_GAS_PRICE_ORACLE,
  encodeAvantisExecuteOrder,
  encodeGetL1Fee,
  evaluateAvantisTrade,
  scanAvantisBase,
} from "../../avantis_base_keeper.mjs";
import {
  FLEET_KERNELS_CONTRACT,
  LIVE_BROADCAST_CAPABLE,
  PGA_ADVISORY_SCHEMA,
  appendRotatedEvent,
  attemptBroadcastGuard,
  createCoalescedLoop,
  createWsNewHeadsTrigger,
  loadNativeKeeperKernels,
  loadRunnerConfig,
  CHAINLINK_ETH_USD_MAINNET,
  CHAINLINK_ETH_USD_BASE,
  readChainlinkEthUsd,
  keeperSimulationEvidence,
  main as runKeeperMain,
  mcErc4626PendleQuoteTwin,
  mcPgaNashTipWeiTwin,
  nativeKeeperKernelsStatus,
  quoteKeeperVaultErc4626,
  readPgaFeeAdvisory,
  runKeeperCycle,
  sizeKeeperVaultAndPgaBid,
  solveKeeperPgaNashTipWei,
  validateWsUrl,
} from "../../keeper_runner.mjs";
import { attestingFetch } from "./attested_multicall_fixture.mjs";

// Helper to ABI-encode Multicall3 aggregate3 output `((bool,bytes)[])` in tests
function encodeAggregate3Output(results) {
  const encodedTuples = results.map(({ success, returnData }) => {
    const dataBlock = encodeDynamicBytes(returnData);
    return padBool(success) + padUint256(64n) + dataBlock;
  });
  const count = BigInt(encodedTuples.length);
  const heads = [];
  let relBytes = count * 32n;
  for (const tup of encodedTuples) {
    heads.push(padUint256(relBytes));
    relBytes += BigInt(tup.length / 2);
  }
  return `0x${padUint256(32n)}${padUint256(count)}${heads.join("")}${encodedTuples.join("")}`;
}

function makeTempDir(prefix) {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

// Wave 58: live Chainlink ETH/USD AggregatorV3 replies (latestRoundData / decimals) for runner tests
function chainlinkReply(tx, { updatedAtS, answer = 3_000_00000000n, decimals = 8n } = {}) {
  const to = String(tx?.to || "").toLowerCase();
  if (to !== CHAINLINK_ETH_USD_MAINNET && to !== CHAINLINK_ETH_USD_BASE) return null;
  if (tx.data === "0x313ce567") return { result: `0x${padUint256(decimals)}` };
  if (tx.data === "0xfeaf968c") {
    return { result: `0x${padUint256(77n)}${padUint256(answer)}${padUint256(BigInt(updatedAtS))}${padUint256(BigInt(updatedAtS))}${padUint256(77n)}` };
  }
  return null;
}

const HEAD_HASH = `0x${"ab".repeat(32)}`; // every fixture head block: a scan is pinned to its hash

// review r3: every fixture here is one honest node per URL; it answers a scan batch's in-batch attestation itself
function makeJsonFetchMock(handler) {
  return attestingFetch(async (url, init) => {
    const body = JSON.parse(init.body);
    const out = await handler(url, body);
    if (out instanceof Error) throw out;
    const status = out.status ?? 200;
    const text = typeof out.text === "string" ? out.text : JSON.stringify(out.json ?? { jsonrpc: "2.0", id: body.id, result: out.result });
    return { status, text: async () => text };
  });
}

// =============================================================================
// 1. Minimal Pure-BigInt ABI Encoding/Decoding & Fail-Closed Malformed Guards
// =============================================================================

test("ABI primitives encode/decode uint256, address, bytes32, bool with strict fail-closed validation", () => {
  assert.equal(padUint256(0n), "0".repeat(64));
  assert.equal(padUint256(255n), `${"0".repeat(62)}ff`);
  assert.equal(padUint256(MAX_UINT256), "f".repeat(64));
  assert.throws(() => padUint256(-1n), RangeError);
  assert.throws(() => padUint256(MAX_UINT256 + 1n), RangeError);
  assert.throws(() => padUint256(Number.NaN), RangeError);
  assert.throws(() => padUint256(true), TypeError);

  const addr = "0xAbCdEf012345678901234567890123456789aBcD";
  assert.equal(padAddress(addr), "0".repeat(24) + addr.slice(2).toLowerCase());
  assert.throws(() => padAddress("0x1234"), RangeError);
  assert.throws(() => padAddress("not-an-address"), RangeError);

  const ethA = stringToBytes32Hex("ETH-A");
  assert.equal(ethA.length, 66);
  assert.equal(ethA.slice(0, 12), "0x4554482d41");
  assert.equal(padBytes32(ethA), ethA.slice(2));
  assert.throws(() => padBytes32("0x1234"), RangeError);

  const packed = `0x${padUint256(42n)}${padAddress(addr)}${padBool(true)}${padBytes32(ethA)}`;
  assert.equal(decodeUint256At(packed, 0), 42n);
  assert.equal(decodeAddressAt(packed, 1), addr.toLowerCase());
  assert.equal(decodeBoolAt(packed, 2), true);
  assert.equal(decodeBytes32At(packed, 3), ethA);

  // Malformed / truncated / dirty return data MUST fail closed
  assert.throws(() => decodeUint256At("0x", 0), RangeError);
  assert.throws(() => decodeUint256At("0x1234", 0), RangeError);
  assert.throws(() => decodeUint256At("0x123", 0), RangeError); // odd hex length
  assert.throws(() => decodeUint256At("not_hex", 0), RangeError);
  assert.throws(() => decodeUint256At(packed, 4), RangeError); // out of range word
  assert.throws(() => decodeAddressAt(`0x000000000000000000000001${addr.slice(2)}`, 0), RangeError); // dirty upper 12 bytes
  assert.throws(() => decodeBoolAt(`0x${padUint256(2n)}`, 0), RangeError); // invalid bool
});

test("Multicall3 aggregate3 round-trips variable-length results and fails closed on corrupt payloads", () => {
  const targetA = "0x1111111111111111111111111111111111111111";
  const targetB = "0x2222222222222222222222222222222222222222";
  const encoded = encodeAggregate3([
    { target: targetA, allowFailure: true, callData: PEG_KEEPER_SELECTORS.estimateCallerProfit },
    { target: targetB, allowFailure: false, callData: encodeDogBark("ETH-A", targetA, targetB) },
  ]);
  assert.ok(encoded.startsWith(MULTICALL3_AGGREGATE3_SELECTOR));
  // Word 0 after selector = 0x20, Word 1 = length 2
  const payload = `0x${encoded.slice(10)}`;
  assert.equal(decodeUint256At(payload, 0), 32n);
  assert.equal(decodeUint256At(payload, 1), 2n);

  const rawOut = encodeAggregate3Output([
    { success: true, returnData: `0x${padUint256(123_456n)}` },
    { success: false, returnData: "0x" },
    { success: true, returnData: `0x${padUint256(7n)}${padUint256(9n)}` },
  ]);
  const decoded = decodeAggregate3(rawOut);
  assert.equal(decoded.length, 3);
  assert.equal(decoded[0].success, true);
  assert.equal(decodeUint256At(decoded[0].returnData, 0), 123_456n);
  assert.equal(decoded[1].success, false);
  assert.equal(decoded[1].returnData, "0x");
  assert.equal(decoded[2].success, true);
  assert.equal(decodeUint256At(decoded[2].returnData, 1), 9n);

  // Corrupt Multicall3 payloads MUST fail closed
  assert.throws(() => decodeAggregate3("0x"), RangeError);
  assert.throws(() => decodeAggregate3(rawOut.slice(0, rawOut.length - 10)), RangeError); // truncated
  // Corrupt bool word = 2 inside tuple 0
  const corruptBoolOut = `0x${padUint256(32n)}${padUint256(1n)}${padUint256(32n)}${padUint256(2n)}${padUint256(64n)}${padUint256(0n)}`;
  assert.throws(() => decodeAggregate3(corruptBoolOut), RangeError);
  // Misaligned outer offset
  const misalignedOut = `0x${padUint256(15n)}${padUint256(0n)}`;
  assert.throws(() => decodeAggregate3(misalignedOut), RangeError);
});

test("decodeRevertReason decodes Solidity Error(string), Panic(uint256), and custom selectors safely", () => {
  const errMsgHex = `0x${Buffer.from("Dog/not-unsafe", "utf8").toString("hex")}`;
  const errData = encodeCall(ERROR_STRING_SELECTOR, padUint256(32n), encodeDynamicBytes(errMsgHex));
  assert.equal(decodeRevertReason(errData), "Error(Dog/not-unsafe)");

  const panicData = encodeCall(PANIC_UINT256_SELECTOR, padUint256(0x11n));
  assert.equal(decodeRevertReason(panicData), "Panic(0x11)");

  assert.equal(decodeRevertReason("0xdeadbeef"), "CustomError(0xdeadbeef)");
  assert.equal(decodeRevertReason("0x"), "EVM_REVERT_NO_DATA");
});

// =============================================================================
// 2. redactUrl, makeEvmRpc & makeFailoverEvmRpc
// =============================================================================

test("redactUrl scrubs RPC path tokens, query api keys, userinfo, ambiguous @ passwords, and Bearer tokens", () => {
  assert.equal(
    redactUrl("failed POST https://eth-mainnet.g.alchemy.com/v2/FAKE_SECRET_TOKEN_12345 timeout"),
    "failed POST https://eth-mainnet.g.alchemy.com/*** timeout",
  );
  assert.equal(
    redactUrl("wss://rpc.example.com/ws?api-key=MY_SECRET_KEY_999&chain=base"),
    "wss://rpc.example.com/***",
  );
  assert.equal(
    redactUrl("https://alice:supersecret@node.internal:8545/rpc"),
    "https://node.internal:8545/***",
  );
  // Password containing an unencoded "/" and another "@" hides the entire host safely
  assert.equal(
    redactUrl("https://user:p@ss/word@realhost.com/v1"),
    "https://***/***",
  );
  assert.equal(
    redactUrl("Authorization: Bearer eyJhbGciOiFAKE_TOKEN_VALUE_12345"),
    "Authorization: Bearer ***",
  );
  assert.equal(
    redactUrl(new Error("connect ETIMEDOUT https://user:pw@rpc.example.org/secret-path")),
    "connect ETIMEDOUT https://rpc.example.org/***",
  );
  assert.equal(redactUrl(null), "");
  assert.equal(redactUrl("https://mainnet.base.org"), "https://mainnet.base.org");
});

test("makeEvmRpc verifies chainId, retries 429 rate-limits, and fails closed on chain mismatch", async () => {
  let attempts = 0;
  const sent = [];
  const fetchMock = makeJsonFetchMock(async (_url, body) => {
    sent.push(body.method);
    if (body.method === "eth_chainId" && ++attempts === 1) {
      return { status: 429, text: '{"error":{"code":-32005,"message":"rate limited"}}' };
    }
    if (body.method === "eth_chainId") return { result: "0x1" };
    if (body.method === "eth_getBlockByNumber") return { result: { number: "0x1400000", timestamp: "0x6553f100", hash: HEAD_HASH, baseFeePerGas: "0x1" } };
    return { result: "0x" };
  });

  const rpc = makeEvmRpc("https://eth.example.invalid/v2/SECRET_TOKEN_XYZ", {
    fetchImpl: fetchMock,
    expectedChainId: 1,
    retryBaseMs: 1,
    retries: 2,
  });
  assert.equal(rpc.redacted, "https://eth.example.invalid/***");
  assert.equal(await rpc.verifyChainId(1n), 1n);
  assert.equal(attempts, 2, "the rate-limited chain-id read was retried on the same endpoint");
  assert.equal(await rpc.eth_blockNumber(), 0x1400000n, "the verified head's number");
  assert.equal(sent.includes("eth_blockNumber"), false, "answered from the head read with the chain check, not by a separate unpinned read");
  await assert.rejects(() => rpc.verifyChainId(8453n), /CHAIN_ID_MISMATCH/);

  // a client built without its chain reads nothing, and no client ever sends a transaction
  sent.length = 0;
  const unbound = makeEvmRpc("https://eth.example.invalid/v2/SECRET_TOKEN_XYZ", { fetchImpl: fetchMock });
  await assert.rejects(() => unbound.eth_blockNumber(), /RPC_CHAIN_UNBOUND/);
  await assert.rejects(() => unbound.eth_call({ to: "0x1111111111111111111111111111111111111111", data: "0x" }), /RPC_CHAIN_UNBOUND/);
  await assert.rejects(() => rpc.call("eth_sendRawTransaction", ["0x02"]), /RPC_METHOD_REFUSED/);
  assert.deepEqual(sent, []);
});

test("makeFailoverEvmRpc switches on transport failure with redacted logs and never fails over on EVM revert", async () => {
  const switches = [];
  let secondaryCalls = 0;
  const fetchMock = makeJsonFetchMock(async (url, body) => {
    if (body.method === "eth_chainId") return { result: "0x1" };
    if (url.includes("primary")) throw new Error(`ECONNREFUSED ${url}`); // the primary answers its chain id, nothing else
    if (body.method === "eth_getBlockByNumber") return { result: { number: "0x64", timestamp: "0x6553f100", hash: HEAD_HASH, baseFeePerGas: "0x1" } };
    secondaryCalls += 1;
    return { json: { jsonrpc: "2.0", id: body.id, error: { code: 3, message: "execution reverted", data: "0x" } } };
  });

  const rpc = makeFailoverEvmRpc(
    ["https://primary.example.invalid/SECRET_A", "https://secondary.example.invalid/SECRET_B"],
    {
      fetchImpl: fetchMock,
      expectedChainId: 1,
      health: new Map(),
      retries: 0,
      onSwitch: (sw) => switches.push(sw),
    },
  );

  // Transport failure on primary -> fails over to secondary cleanly
  assert.equal(await rpc.eth_blockNumber(), 100n);
  assert.equal(rpc.activeIndex(), 1);
  assert.equal(switches.length, 1);
  assert.equal(switches[0].from, "https://primary.example.invalid/***");
  assert.equal(switches[0].to, "https://secondary.example.invalid/***");
  assert.ok(!switches[0].reason.includes("SECRET_A"));

  // Deterministic EVM revert on active secondary -> propagates immediately without switching
  const before = secondaryCalls;
  await assert.rejects(() => rpc.eth_call({ to: "0x1111111111111111111111111111111111111111", data: "0xa2e62045" }), /reverted/);
  assert.equal(secondaryCalls, before + 1);
  assert.equal(rpc.activeIndex(), 1);
});

// =============================================================================
// 3. Curve PegKeeperV2.update() Keeper
// =============================================================================

test("Curve PegKeeperV2 evaluates exact BigInt profit vs EIP-1559 gas, cooldowns, and caps", () => {
  const poolAddr = "0x3333333333333333333333333333333333333333";
  const ethPx = parseDecimalToBigInt("3000", 18); // $3,000 ETH

  // Profitable: $45 caller profit (45 crvUSD @ $1), 300k gas @ 20 gwei = 0.006 ETH = $18 -> net = $27 >= $2
  const ok = evaluatePegKeeperOpportunity({
    poolId: "crvUSD-USDC-pkv2",
    poolAddress: poolAddr,
    estimatedCallerProfitRaw: 45n * WAD,
    lastChangeS: 1_700_000_000n,
    actionDelayS: 900n,
    blockTimestampS: 1_700_001_000n,
    nowS: 1_700_001_005n,
    gasUnits: 300_000n,
    baseFeeWei: 19n * GWEI,
    priorityFeeWei: 1n * GWEI,
    ethPriceUsdWad: ethPx,
    minProfitUsdWad: parseDecimalToBigInt("2.00", 18),
    callerShareBps: 2_500n,
  });
  assert.equal(ok.executable, true);
  assert.equal(ok.action, "EXECUTABLE");
  assert.equal(ok.grossRewardUsd, "45");
  assert.equal(ok.gasCostUsd, "18");
  assert.equal(ok.netProfitUsd, "27");

  // Cooldown active (only 300s elapsed of 900s action_delay)
  const cooling = evaluatePegKeeperOpportunity({
    poolId: "crvUSD-USDC-pkv2",
    poolAddress: poolAddr,
    estimatedCallerProfitRaw: 45n * WAD,
    lastChangeS: 1_700_000_000n,
    actionDelayS: 900n,
    blockTimestampS: 1_700_000_300n,
    gasUnits: 300_000n,
    baseFeeWei: 20n * GWEI,
    ethPriceUsdWad: ethPx,
  });
  assert.equal(cooling.executable, false);
  assert.equal(cooling.skipReason, "PEG_KEEPER_ACTION_DELAY_ACTIVE");
  assert.equal(cooling.cooldownRemainingS, "600");

  // Caller share below gas ($10 profit vs $18 gas)
  const lowProfit = evaluatePegKeeperOpportunity({
    poolId: "crvUSD-USDC-pkv2",
    poolAddress: poolAddr,
    estimatedCallerProfitRaw: 10n * WAD,
    blockTimestampS: 1_700_001_000n,
    gasUnits: 300_000n,
    baseFeeWei: 20n * GWEI,
    ethPriceUsdWad: ethPx,
  });
  assert.equal(lowProfit.executable, false);
  assert.equal(lowProfit.skipReason, "CALLER_SHARE_BELOW_GAS");

  // Base fee above cap
  const highGas = evaluatePegKeeperOpportunity({
    poolId: "crvUSD-USDC-pkv2",
    poolAddress: poolAddr,
    estimatedCallerProfitRaw: 100n * WAD,
    blockTimestampS: 1_700_001_000n,
    gasUnits: 300_000n,
    baseFeeWei: 60n * GWEI,
    maxBaseFeeWei: 50n * GWEI,
    ethPriceUsdWad: ethPx,
  });
  assert.equal(highGas.executable, false);
  assert.equal(highGas.skipReason, "BASE_FEE_ABOVE_CAP");

  // Stale block telemetry fails closed
  const stale = evaluatePegKeeperOpportunity({
    poolId: "crvUSD-USDC-pkv2",
    poolAddress: poolAddr,
    estimatedCallerProfitRaw: 100n * WAD,
    blockTimestampS: 1_700_000_000n,
    nowS: 1_700_000_120n,
    maxBlockAgeS: 30,
    gasUnits: 300_000n,
    baseFeeWei: 10n * GWEI,
    ethPriceUsdWad: ethPx,
  });
  assert.equal(stale.executable, false);
  assert.equal(stale.skipReason, "STALE_BLOCK_TELEMETRY");
});

test("scanPegKeepersV2 batches Multicall3 reads and dry-run simulates profitable update()", async () => {
  const poolOk = "0x3333333333333333333333333333333333333331";
  const poolCorrupt = "0x3333333333333333333333333333333333333332";
  const blockTs = 1_700_002_000n;
  let simCallSeen = false;
  let estGasSeen = false;

  const fetchMock = makeJsonFetchMock(async (_url, body) => {
    if (body.method === "eth_chainId") return { result: "0x1" };
    if (body.method === "eth_getBlockByNumber") {
      return {
        result: {
          number: "0x1400001",
          hash: HEAD_HASH,
          timestamp: `0x${blockTs.toString(16)}`,
          baseFeePerGas: `0x${(10n * GWEI).toString(16)}`,
          gasLimit: "0x1c9c380",
        },
      };
    }
    if (body.method === "eth_call") {
      const tx = body.params[0];
      if (tx.to === MULTICALL3_ADDRESS.toLowerCase()) {
        // 2 pools x 4 reads each = 8 Multicall3 subcalls
        return {
          result: encodeAggregate3Output([
            // poolOk: 30 crvUSD profit, lastChange 1500s ago, actionDelay 900s, debt 500k
            { success: true, returnData: `0x${padUint256(30n * WAD)}` },
            { success: true, returnData: `0x${padUint256(blockTs - 1500n)}` },
            { success: true, returnData: `0x${padUint256(900n)}` },
            { success: true, returnData: `0x${padUint256(500_000n * WAD)}` },
            // poolCorrupt: short malformed return data for estimate_caller_profit() -> fail closed!
            { success: true, returnData: "0x1234" },
            { success: true, returnData: `0x${padUint256(0n)}` },
            { success: true, returnData: `0x${padUint256(900n)}` },
            { success: true, returnData: `0x${padUint256(0n)}` },
          ]),
        };
      }
      if (tx.to === poolOk && tx.data === encodePegKeeperUpdate()) {
        simCallSeen = true;
        return { result: `0x${padUint256(28n * WAD)}` }; // actual simulated profit 28 crvUSD
      }
    }
    if (body.method === "eth_estimateGas") {
      estGasSeen = true;
      return { result: `0x${(200_000n).toString(16)}` };
    }
    throw new Error(`unexpected RPC ${body.method}`);
  });

  const rpc = makeEvmRpc("https://eth.example.invalid", { fetchImpl: fetchMock });
  const res = await scanPegKeepersV2({
    rpc,
    pools: [
      { id: "usdc-pk", address: poolOk },
      { id: "bad-pk", address: poolCorrupt },
    ],
    ethPriceUsdWad: parseDecimalToBigInt("3000", 18),
    nowS: () => Number(blockTs) + 3,
  });

  assert.equal(simCallSeen, true);
  assert.equal(estGasSeen, true);
  assert.equal(res.scanned, 2);
  assert.equal(res.ready, 1);
  assert.equal(res.opportunities[0].action, "SIMULATED_READY");
  assert.equal(res.opportunities[0].simReturnedProfitRaw, (28n * WAD).toString());
  assert.equal(res.opportunities[0].tx.data, PEG_KEEPER_SELECTORS.update);
  // Corrupt pool failed closed!
  assert.equal(res.opportunities[1].executable, false);
  assert.match(res.opportunities[1].skipReason, /^MALFORMED_RETURN_DATA/);
});

// =============================================================================
// 4. Sky / MakerDAO Dog.bark() & Clipper.redo() Keeper
// =============================================================================

test("Sky computeKickBountyRad computes exact tip + chip * tab in 1e45 RAD precision", () => {
  // tip = 5 DAI (5e45), chip = 0.1% (0.001e18 = 1e15), tab = 100,000 DAI (100000e45)
  // Expected: 5 + 100 = 105 DAI exact!
  const b = computeKickBountyRad({
    tipRad: 5n * RAD,
    chipWad: 10n ** 15n,
    tabRad: 100_000n * RAD,
  });
  assert.equal(b.tipRad, 5n * RAD);
  assert.equal(b.chipRad, 100n * RAD);
  assert.equal(b.totalRad, 105n * RAD);
  assert.equal(b.totalDaiWad, 105n * WAD);
});

test("Sky evaluateSkyBark checks unsafe vault, Hole capacity, exact bounty, and healthy rejection", () => {
  const urn = "0x4444444444444444444444444444444444444444";
  const ethPx = parseDecimalToBigInt("3000", 18);

  // Unsafe vault: ink=10 ETH, spot=1800 RAY -> collateral=18,000 RAD; art=20,000, rate=1.0 RAY -> debt=20,000 RAD (HF=0.90)
  // chop=1.13 WAD -> tab = 22,600 RAD; tip=5 DAI, chip=0.1% -> bounty = 5 + 22.6 = 27.6 DAI
  // gas: 400k @ 10 gwei = 0.004 ETH = $12 -> net = $15.60 >= $5
  const barkOk = evaluateSkyBark({
    ilkLabel: "ETH-A",
    urn,
    inkWad: 10n * WAD,
    artWad: 20_000n * WAD,
    rateRay: RAY,
    spotRay: 1_800n * RAY,
    chopWad: 113n * 10n ** 16n,
    dogHoleRad: 10_000_000n * RAD,
    dogDirtRad: 1_000_000n * RAD,
    ilkHoleRad: 5_000_000n * RAD,
    ilkDirtRad: 0n,
    tipRad: 5n * RAD,
    chipWad: 10n ** 15n,
    gasUnits: 400_000n,
    baseFeeWei: 10n * GWEI,
    ethPriceUsdWad: ethPx,
    minProfitUsdWad: parseDecimalToBigInt("5.00", 18),
  });
  assert.equal(barkOk.executable, true);
  assert.equal(barkOk.healthFactor, "0.9");
  assert.equal(barkOk.grossRewardUsd, "27.6");
  assert.equal(barkOk.gasCostUsd, "12");
  assert.equal(barkOk.netProfitUsd, "15.6");

  // Healthy vault (HF = 1.10) cannot be barked
  const healthy = evaluateSkyBark({
    ilkLabel: "ETH-A",
    urn,
    inkWad: 10n * WAD,
    artWad: 20_000n * WAD,
    rateRay: RAY,
    spotRay: 2_200n * RAY,
    chopWad: 113n * 10n ** 16n,
    dogHoleRad: 10_000_000n * RAD,
    dogDirtRad: 0n,
    ilkHoleRad: 5_000_000n * RAD,
    ilkDirtRad: 0n,
    tipRad: 5n * RAD,
    chipWad: 10n ** 15n,
    gasUnits: 400_000n,
    baseFeeWei: 10n * GWEI,
    ethPriceUsdWad: ethPx,
  });
  assert.equal(healthy.executable, false);
  assert.equal(healthy.skipReason, "VAULT_HEALTHY_CANNOT_BARK");

  // Hole capacity exceeded (available Hole = 10,000 DAI < 22,600 DAI tab)
  const holeFull = evaluateSkyBark({
    ilkLabel: "ETH-A",
    urn,
    inkWad: 10n * WAD,
    artWad: 20_000n * WAD,
    rateRay: RAY,
    spotRay: 1_800n * RAY,
    chopWad: 113n * 10n ** 16n,
    dogHoleRad: 100_000n * RAD,
    dogDirtRad: 90_000n * RAD,
    ilkHoleRad: 5_000_000n * RAD,
    ilkDirtRad: 0n,
    tipRad: 5n * RAD,
    chipWad: 10n ** 15n,
    gasUnits: 400_000n,
    baseFeeWei: 10n * GWEI,
    ethPriceUsdWad: ethPx,
    allowPartialHole: false,
  });
  assert.equal(holeFull.executable, false);
  assert.equal(holeFull.skipReason, "DOG_HOLE_CAPACITY_EXCEEDED");

  // Wave 58: Dog.bark liquidates partially into the remaining room by default (allowPartialHole: true)
  const partial = evaluateSkyBark({
    ilkLabel: "ETH-A",
    urn,
    inkWad: 10n * WAD,
    artWad: 20_000n * WAD,
    rateRay: RAY,
    spotRay: 1_800n * RAY,
    chopWad: 113n * 10n ** 16n,
    dogHoleRad: 100_000n * RAD,
    dogDirtRad: 80_000n * RAD, // 20,000 DAI room < 22,600 tab
    ilkHoleRad: 5_000_000n * RAD,
    ilkDirtRad: 0n,
    tipRad: 5n * RAD,
    chipWad: 10n ** 15n, // 5 + 20 = 25 DAI
    gasUnits: 400_000n,
    baseFeeWei: 10n * GWEI,
    ethPriceUsdWad: ethPx,
  });
  assert.equal(partial.partialHole, true);
  assert.equal(partial.executable, true);
  assert.equal(partial.grossRewardUsd, "25");
  // ...but a partial tab below the ilk dust is refused (Dog/dusty-auction-from-partial-liquidation)
  const dusty = evaluateSkyBark({
    ilkLabel: "ETH-A",
    urn,
    inkWad: 10n * WAD,
    artWad: 20_000n * WAD,
    rateRay: RAY,
    spotRay: 1_800n * RAY,
    chopWad: 113n * 10n ** 16n,
    dogHoleRad: 100_000n * RAD,
    dogDirtRad: 99_000n * RAD, // 1,000 DAI room
    ilkHoleRad: 5_000_000n * RAD,
    ilkDirtRad: 0n,
    tipRad: 5n * RAD,
    chipWad: 10n ** 15n,
    gasUnits: 400_000n,
    baseFeeWei: 10n * GWEI,
    ethPriceUsdWad: ethPx,
    dustRad: 7_500n * RAD,
  });
  assert.equal(dusty.skipReason, "DUSTY_PARTIAL_LIQUIDATION");
});

test("Sky evaluateClipperRedo detects tail expiry, cusp price drop, and rejects active fresh auctions", () => {
  const clipper = "0x5555555555555555555555555555555555555555";
  const ethPx = parseDecimalToBigInt("3000", 18);

  // Wave 58: Clipper.status uses a STRICT `block.timestamp - tic > tail`; elapsed == tail is not yet redoable
  const chost = { chostRad: 10_000n * RAD, feedPriceRay: 2_000n * RAY }; // tab 50k >= 10k, lot 20 x 2000 = 40k >= 10k
  const atTail = evaluateClipperRedo({
    ilkLabel: "ETH-A",
    clipperAddress: clipper,
    auctionId: 41n,
    tabRad: 50_000n * RAD,
    lotWad: 20n * WAD,
    ticS: 1_700_000_000n,
    topRay: 3_000n * RAY,
    blockTimestampS: 1_700_007_200n,
    tailS: 7_200n,
    cuspRay: 4n * 10n ** 26n,
    currentPriceRay: 2_000n * RAY,
    tipRad: 10n * RAD,
    chipWad: 10n ** 15n,
    gasUnits: 200_000n,
    baseFeeWei: 10n * GWEI,
    ethPriceUsdWad: ethPx,
    ...chost,
  });
  assert.equal(atTail.needsRedo, false);
  assert.equal(atTail.skipReason, "AUCTION_NOT_ELIGIBLE_FOR_REDO");

  // Tail expired: elapsed = 7201s > tail 7200s
  const tailHit = evaluateClipperRedo({
    ...chost,
    ilkLabel: "ETH-A",
    clipperAddress: clipper,
    auctionId: 42n,
    tabRad: 50_000n * RAD,
    lotWad: 20n * WAD,
    ticS: 1_700_000_000n,
    topRay: 3_000n * RAY,
    blockTimestampS: 1_700_007_201n,
    tailS: 7_200n,
    cuspRay: 4n * 10n ** 26n, // 0.40 RAY
    currentPriceRay: 2_000n * RAY,
    tipRad: 10n * RAD,
    chipWad: 10n ** 15n, // 0.1% -> 50 DAI + 10 DAI = 60 DAI
    gasUnits: 200_000n,
    baseFeeWei: 10n * GWEI, // $6 gas
    ethPriceUsdWad: ethPx,
  });
  assert.equal(tailHit.executable, true);
  assert.equal(tailHit.needsRedo, true);
  assert.equal(tailHit.redoTrigger, "TAIL_EXPIRED");
  assert.equal(tailHit.grossRewardUsd, "60");
  assert.equal(tailHit.netProfitUsd, "54");

  // chost gate: a dusty auction (lot x feedPrice < chost) pays $0 and is never sent; unknown chost fails closed
  const dustyRedo = evaluateClipperRedo({
    ilkLabel: "ETH-A",
    clipperAddress: clipper,
    auctionId: 46n,
    tabRad: 50_000n * RAD,
    lotWad: 2n * WAD,
    ticS: 1_700_000_000n,
    topRay: 3_000n * RAY,
    blockTimestampS: 1_700_009_000n,
    tailS: 7_200n,
    cuspRay: 4n * 10n ** 26n,
    tipRad: 10n * RAD,
    chipWad: 10n ** 15n,
    gasUnits: 200_000n,
    baseFeeWei: 10n * GWEI,
    ethPriceUsdWad: ethPx,
    ...chost, // 2 x 2000 = 4,000 < 10,000 chost
  });
  assert.equal(dustyRedo.skipReason, "DUSTY_AUCTION_NO_INCENTIVE");
  assert.equal(dustyRedo.grossRewardUsd, "0");
  const unknownChost = evaluateClipperRedo({
    ilkLabel: "ETH-A",
    clipperAddress: clipper,
    auctionId: 47n,
    tabRad: 50_000n * RAD,
    lotWad: 20n * WAD,
    ticS: 1_700_000_000n,
    topRay: 3_000n * RAY,
    blockTimestampS: 1_700_009_000n,
    tailS: 7_200n,
    cuspRay: 4n * 10n ** 26n,
    tipRad: 10n * RAD,
    chipWad: 10n ** 15n,
    gasUnits: 200_000n,
    baseFeeWei: 10n * GWEI,
    ethPriceUsdWad: ethPx,
  });
  assert.equal(unknownChost.skipReason, "CHOST_UNVERIFIED_FAIL_CLOSED");

  // Cusp breached (elapsed 600s < tail 7200s, but price 1100 / top 3000 = 0.366 < 0.40 cusp)
  const cuspHit = evaluateClipperRedo({
    ...chost,
    ilkLabel: "ETH-A",
    clipperAddress: clipper,
    auctionId: 43n,
    tabRad: 50_000n * RAD,
    lotWad: 20n * WAD,
    ticS: 1_700_000_000n,
    topRay: 3_000n * RAY,
    blockTimestampS: 1_700_000_600n,
    tailS: 7_200n,
    cuspRay: 4n * 10n ** 26n,
    currentPriceRay: 1_100n * RAY,
    tipRad: 10n * RAD,
    chipWad: 10n ** 15n,
    gasUnits: 200_000n,
    baseFeeWei: 10n * GWEI,
    ethPriceUsdWad: ethPx,
  });
  assert.equal(cuspHit.executable, true);
  assert.equal(cuspHit.redoTrigger, "CUSP_BREACHED");

  // Fresh auction not eligible for redo
  const fresh = evaluateClipperRedo({
    ...chost,
    ilkLabel: "ETH-A",
    clipperAddress: clipper,
    auctionId: 44n,
    tabRad: 50_000n * RAD,
    lotWad: 20n * WAD,
    ticS: 1_700_000_000n,
    topRay: 3_000n * RAY,
    blockTimestampS: 1_700_000_600n,
    tailS: 7_200n,
    cuspRay: 4n * 10n ** 26n,
    currentPriceRay: 2_500n * RAY,
    tipRad: 10n * RAD,
    chipWad: 10n ** 15n,
    gasUnits: 200_000n,
    baseFeeWei: 10n * GWEI,
    ethPriceUsdWad: ethPx,
  });
  assert.equal(fresh.executable, false);
  assert.equal(fresh.skipReason, "AUCTION_NOT_ELIGIBLE_FOR_REDO");

  // Future tic fails closed
  const future = evaluateClipperRedo({
    ilkLabel: "ETH-A",
    clipperAddress: clipper,
    auctionId: 45n,
    tabRad: 50_000n * RAD,
    lotWad: 20n * WAD,
    ticS: 1_700_009_999n,
    topRay: 3_000n * RAY,
    blockTimestampS: 1_700_000_600n,
    tailS: 7_200n,
    cuspRay: 4n * 10n ** 26n,
    tipRad: 10n * RAD,
    chipWad: 10n ** 15n,
    gasUnits: 200_000n,
    baseFeeWei: 10n * GWEI,
    ethPriceUsdWad: ethPx,
  });
  assert.equal(future.executable, false);
  assert.equal(future.skipReason, "FUTURE_AUCTION_TIMESTAMP");
});

test("scanSkyBarkRedo executes Multicall3 reads and dry-run simulates both Dog.bark and Clipper.redo", async () => {
  const dog = "0x6666666666666666666666666666666666666661";
  const vat = "0x6666666666666666666666666666666666666662";
  const clip = "0x6666666666666666666666666666666666666663";
  const urn = "0x6666666666666666666666666666666666666664";
  const kpr = "0x6666666666666666666666666666666666666665";
  const blockTs = 1_700_010_000n;
  let mcStep = 0;

  const fetchMock = makeJsonFetchMock(async (_url, body) => {
    if (body.method === "eth_chainId") return { result: "0x1" };
    if (body.method === "eth_getBlockByNumber") {
      return {
        result: {
          number: "0x1400010",
          hash: HEAD_HASH,
          timestamp: `0x${blockTs.toString(16)}`,
          baseFeePerGas: `0x${(5n * GWEI).toString(16)}`,
          gasLimit: "0x1c9c380",
        },
      };
    }
    if (body.method === "eth_call") {
      const tx = body.params[0];
      if (tx.to === MULTICALL3_ADDRESS.toLowerCase()) {
        mcStep += 1;
        if (mcStep === 1) {
          // Dog.Hole, Dog.Dirt, Dog.ilks, Vat.ilks, Vat.urns
          return {
            result: encodeAggregate3Output([
              { success: true, returnData: `0x${padUint256(10_000_000n * RAD)}` },
              { success: true, returnData: `0x${padUint256(0n)}` },
              {
                success: true,
                returnData: `0x${padAddress(clip)}${padUint256(113n * 10n ** 16n)}${padUint256(5_000_000n * RAD)}${padUint256(0n)}`,
              },
              {
                success: true,
                returnData: `0x${padUint256(0n)}${padUint256(RAY)}${padUint256(1_700n * RAY)}${padUint256(0n)}${padUint256(0n)}`,
              },
              { success: true, returnData: `0x${padUint256(10n * WAD)}${padUint256(20_000n * WAD)}` },
            ]),
          };
        }
        if (mcStep === 2) {
          // Clipper.tip, Clipper.chip
          return {
            result: encodeAggregate3Output([
              { success: true, returnData: `0x${padUint256(10n * RAD)}` },
              { success: true, returnData: `0x${padUint256(10n ** 15n)}` },
            ]),
          };
        }
        if (mcStep === 4) {
          // Wave 58 chost feed: Vat.ilks(ilk) spot=1700 RAY, Spotter.ilks(ilk) mat=1.5 RAY -> feed = 2550 RAY
          return {
            result: encodeAggregate3Output([
              { success: true, returnData: `0x${padUint256(0n)}${padUint256(RAY)}${padUint256(1_700n * RAY)}${padUint256(0n)}${padUint256(0n)}` },
              { success: true, returnData: `0x${padAddress(urn)}${padUint256(15n * 10n ** 26n)}` },
            ]),
          };
        }
        // mcStep === 3: Clipper redo batch (tip, chip, tail, cusp, chost, ilk, sales(7), getStatus(7))
        return {
          result: encodeAggregate3Output([
            { success: true, returnData: `0x${padUint256(10n * RAD)}` },
            { success: true, returnData: `0x${padUint256(10n ** 15n)}` },
            { success: true, returnData: `0x${padUint256(3600n)}` },
            { success: true, returnData: `0x${padUint256(4n * 10n ** 26n)}` },
            { success: true, returnData: `0x${padUint256(5_000n * RAD)}` },
            { success: true, returnData: `0x${"45".repeat(32)}` },
            {
              success: true,
              returnData: `0x${padUint256(1n)}${padUint256(40_000n * RAD)}${padUint256(15n * WAD)}${padAddress(urn)}${padUint256(blockTs - 5000n)}${padUint256(3000n * RAY)}`,
            },
            {
              success: true,
              returnData: `0x${padBool(true)}${padUint256(1500n * RAY)}${padUint256(15n * WAD)}${padUint256(40_000n * RAD)}`,
            },
          ]),
        };
      }
      if (tx.to === dog) {
        assert.ok(tx.data.startsWith(SKY_SELECTORS.dogBark));
        return { result: `0x${padUint256(99n)}` };
      }
      if (tx.to === clip) {
        assert.ok(tx.data.startsWith(SKY_SELECTORS.clipperRedo));
        return { result: "0x" };
      }
    }
    if (body.method === "eth_estimateGas") {
      return { result: `0x${(250_000n).toString(16)}` };
    }
    throw new Error(`unexpected RPC ${body.method}`);
  });

  const rpc = makeEvmRpc("https://eth.example.invalid", { fetchImpl: fetchMock });
  const res = await scanSkyBarkRedo({
    rpc,
    dogAddress: dog,
    vatAddress: vat,
    spotterAddress: "0x6666666666666666666666666666666666666666",
    keeperAddress: kpr,
    vaults: [{ ilk: "ETH-A", urn }],
    auctions: [{ ilk: "ETH-A", clipper: clip, auctionId: 7n }],
    ethPriceUsdWad: parseDecimalToBigInt("3000", 18),
    nowS: () => Number(blockTs) + 3, // the fixture head is fresh on the scan's clock
  });

  assert.equal(res.ready, 2);
  assert.equal(res.opportunities[0].keeper, "sky_dog_bark");
  assert.equal(res.opportunities[0].action, "SIMULATED_READY");
  assert.equal(res.opportunities[0].simAuctionId, "99");
  assert.equal(res.opportunities[0].tx.data, encodeDogBark("ETH-A", urn, kpr));

  assert.equal(res.opportunities[1].keeper, "sky_clipper_redo");
  assert.equal(res.opportunities[1].action, "SIMULATED_READY");
  assert.equal(res.opportunities[1].tx.data, encodeClipperRedo(7n, kpr));
  assert.equal(res.opportunities[1].chostStatus, "OK");
  assert.equal(SKY_SELECTORS.clipperStatus, "0x5c622a0e", "Clipper.getStatus(uint256)");
});

// =============================================================================
// 5. Avantis (Base 8453) Perp Liquidation & TP/SL Keeper
// =============================================================================

test("Avantis evaluates liquidation, TP, SL, Base L2+L1 fees, stale oracle rejection, and $0 collateral invariant", () => {
  const trader = "0x7777777777777777777777777777777777777777";
  const ethPx = parseDecimalToBigInt("3000", 18);
  const nowS = 1_700_020_000;

  const baseTrade = {
    tradeId: "eth-long-1",
    trader,
    pairIndex: 0n,
    tradeIndex: 1n,
    market: "ETH/USD",
    side: "long",
    collateralUsdWad: parseDecimalToBigInt("1000", 18),
    notionalUsdWad: parseDecimalToBigInt("10000", 18), // 10x leverage
    openPriceUsdWad: parseDecimalToBigInt("3000", 18),
    tpPriceUsdWad: parseDecimalToBigInt("3300", 18),
    slPriceUsdWad: parseDecimalToBigInt("2850", 18),
    borrowRolloverFeesUsdWad: parseDecimalToBigInt("20", 18),
    executionFeeUsdWad: parseDecimalToBigInt("1.50", 18),
    liquidationBonusBps: 500n, // 5% of collateral
    keeperBonusShareWad: parseDecimalToBigInt("0.20", 18), // 20% share -> $10 bonus
    l2GasUnits: 400_000n,
    l2BaseFeeWei: 10_000_000n,     // 0.01 gwei on Base
    l2PriorityFeeWei: 1_000_000n,  // 0.001 gwei
    l1DataFeeWei: 20_000_000_000_000n, // 0.00002 ETH (~$0.06)
    ethPriceUsdWad: ethPx,
    nowS,
    maxOracleAgeS: 15,
  };

  // 1. Liquidation hit: price drops to $2730 -> PnL = -9% * 10,000 = -$900, minus $20 fees = -$920 loss >= $900 (90% threshold)!
  const liq = evaluateAvantisTrade({
    ...baseTrade,
    oracleQuote: { priceUsdWad: parseDecimalToBigInt("2730", 18), publishTimeS: nowS - 4 },
  });
  assert.equal(liq.executable, true);
  assert.equal(liq.triggerType, "liquidation");
  assert.equal(liq.liquidationBonusUsd, "10");
  assert.equal(liq.grossRewardUsd, "11.5");
  assert.ok(liq.netProfitUsdWad > parseDecimalToBigInt("11.40", 18));

  // 2. Take-Profit hit on long (mark $3310 >= TP $3300)
  const tp = evaluateAvantisTrade({
    ...baseTrade,
    oracleQuote: { priceUsdWad: parseDecimalToBigInt("3310", 18), publishTimeS: nowS - 2 },
  });
  assert.equal(tp.executable, true);
  assert.equal(tp.triggerType, "take_profit");
  assert.equal(tp.liquidationBonusUsd, "0"); // no liq bonus on TP
  assert.equal(tp.grossRewardUsd, "1.5");

  // 3. Stop-Loss hit on short (mark $3160 >= SL $3150, but loss -$533 < $900 liq threshold)
  const shortSl = evaluateAvantisTrade({
    ...baseTrade,
    side: "short",
    tpPriceUsdWad: parseDecimalToBigInt("2700", 18),
    slPriceUsdWad: parseDecimalToBigInt("3150", 18),
    oracleQuote: { priceUsdWad: parseDecimalToBigInt("3160", 18), publishTimeS: nowS - 1 },
  });
  assert.equal(shortSl.executable, true);
  assert.equal(shortSl.triggerType, "stop_loss");

  // 4. Not triggered (price $3050 inside SL/TP)
  const notHit = evaluateAvantisTrade({
    ...baseTrade,
    oracleQuote: { priceUsdWad: parseDecimalToBigInt("3050", 18), publishTimeS: nowS - 1 },
  });
  assert.equal(notHit.executable, false);
  assert.equal(notHit.skipReason, "TRIGGER_NOT_MET");

  // 5. Stale oracle price rejected fail-closed (25s > 15s maxOracleAgeS)
  const stale = evaluateAvantisTrade({
    ...baseTrade,
    oracleQuote: { priceUsdWad: parseDecimalToBigInt("2700", 18), publishTimeS: nowS - 25 },
  });
  assert.equal(stale.executable, false);
  assert.equal(stale.skipReason, "STALE_ORACLE_PRICE");
  assert.equal(stale.oracleAgeS, 25);

  // 6. Future oracle price rejected fail-closed
  const futureOracle = evaluateAvantisTrade({
    ...baseTrade,
    oracleQuote: { priceUsdWad: parseDecimalToBigInt("2700", 18), publishTimeS: nowS + 5 },
  });
  assert.equal(futureOracle.executable, false);
  assert.equal(futureOracle.skipReason, "FUTURE_ORACLE_PRICE");

  // 7. Missing oracle quote rejected fail-closed
  const missingOracle = evaluateAvantisTrade({ ...baseTrade, oracleQuote: null });
  assert.equal(missingOracle.executable, false);
  assert.equal(missingOracle.skipReason, "MISSING_ORACLE_PRICE");

  // 8. L1 DA fee + L2 gas exceeding execution fee rejected
  const highL1 = evaluateAvantisTrade({
    ...baseTrade,
    l1DataFeeWei: 1_000_000_000_000_000n, // 0.001 ETH = $3.00 > $1.50 TP fee
    oracleQuote: { priceUsdWad: parseDecimalToBigInt("3310", 18), publishTimeS: nowS - 1 },
  });
  assert.equal(highL1.executable, false);
  assert.equal(highL1.skipReason, "GAS_AND_L1_FEE_EXCEED_PAYOUT");

  // 9. Non-zero keeper collateral violates $0-collateral invariant and throws
  assert.throws(
    () =>
      evaluateAvantisTrade({
        ...baseTrade,
        keeperCollateralRequiredUsdWad: parseDecimalToBigInt("100", 18),
        oracleQuote: { priceUsdWad: parseDecimalToBigInt("3310", 18), publishTimeS: nowS - 1 },
      }),
    /\$0 keeper collateral/,
  );

  // 10. Short liquidation & short TP + gas coverage ratio gate
  const shortLiq = evaluateAvantisTrade({
    ...baseTrade,
    side: "short",
    tpPriceUsdWad: parseDecimalToBigInt("2700", 18),
    slPriceUsdWad: parseDecimalToBigInt("3150", 18),
    oracleQuote: { priceUsdWad: parseDecimalToBigInt("3270", 18), publishTimeS: nowS - 1 },
  });
  assert.equal(shortLiq.executable, true);
  assert.equal(shortLiq.triggerType, "liquidation");

  const lowCoverage = evaluateAvantisTrade({
    ...baseTrade,
    executionFeeUsdWad: parseDecimalToBigInt("1.20", 18),
    l1DataFeeWei: 280_000_000_000_000n, // 0.00028 ETH = $0.84 (+ ~$0.0132 L2 = $0.8532) -> net ~$0.3468 >= $0.25, coverage ~1.40x < 1.50x
    oracleQuote: { priceUsdWad: parseDecimalToBigInt("3310", 18), publishTimeS: nowS - 1 },
  });
  assert.equal(lowCoverage.executable, false);
  assert.equal(lowCoverage.skipReason, "BELOW_MIN_GAS_COVERAGE_RATIO");
});

test("scanAvantisBase enforces Base chainId 8453, queries GasPriceOracle.getL1Fee, and simulates execution", async () => {
  const trading = "0x8888888888888888888888888888888888888881";
  const trader = "0x8888888888888888888888888888888888888882";
  const nowS = 1_700_030_000;
  let l1OracleCalled = false;
  let simCalled = false;

  const fetchMock = makeJsonFetchMock(async (_url, body) => {
    if (body.method === "eth_chainId") return { result: `0x${BASE_CHAIN_ID.toString(16)}` };
    if (body.method === "eth_getBlockByNumber") {
      return {
        result: {
          number: "0x1500000",
          hash: HEAD_HASH,
          timestamp: `0x${nowS.toString(16)}`,
          baseFeePerGas: `0x${(5_000_000n).toString(16)}`, // 0.005 gwei
          gasLimit: "0x3938700",
        },
      };
    }
    if (body.method === "eth_call") {
      const tx = body.params[0];
      if (tx.to === BASE_GAS_PRICE_ORACLE) {
        assert.ok(tx.data.startsWith(AVANTIS_SELECTORS.gasOracleGetL1Fee));
        l1OracleCalled = true;
        return { result: `0x${padUint256(10_000_000_000_000n)}` }; // 0.00001 ETH ($0.03)
      }
      if (tx.to === trading) {
        assert.ok(tx.data.startsWith(AVANTIS_SELECTORS.executeLimitOrder));
        simCalled = true;
        return { result: "0x" };
      }
    }
    if (body.method === "eth_estimateGas") {
      return { result: `0x${(300_000n).toString(16)}` };
    }
    throw new Error(`unexpected RPC ${body.method}`);
  });

  const rpc = makeEvmRpc("https://base.example.invalid", { fetchImpl: fetchMock });
  const res = await scanAvantisBase({
    rpc,
    tradingContract: trading,
    ethPriceUsdWad: parseDecimalToBigInt("3000", 18),
    nowS: () => nowS,
    oracleQuotes: {
      "ETH/USD": { priceUsdWad: parseDecimalToBigInt("3400", 18), publishTimeS: nowS - 3, priceUpdateData: ["0xabcd"] },
    },
    trades: [
      {
        tradeId: "base-tp-1",
        trader,
        pairIndex: 0n,
        tradeIndex: 2n,
        market: "ETH/USD",
        side: "long",
        collateralUsdWad: parseDecimalToBigInt("500", 18),
        notionalUsdWad: parseDecimalToBigInt("5000", 18),
        openPriceUsdWad: parseDecimalToBigInt("3000", 18),
        tpPriceUsdWad: parseDecimalToBigInt("3350", 18),
        executionFeeUsdWad: parseDecimalToBigInt("1.20", 18),
      },
    ],
  });

  assert.equal(l1OracleCalled, true);
  assert.equal(simCalled, true);
  assert.equal(res.ready, 1);
  assert.equal(res.opportunities[0].action, "SIMULATED_READY");
  assert.equal(
    res.opportunities[0].tx.data,
    encodeAvantisExecuteOrder({
      orderType: "take_profit",
      trader,
      pairIndex: 0n,
      tradeIndex: 2n,
      priceUpdateData: ["0xabcd"],
    }),
  );
  assert.ok(encodeGetL1Fee("0xabcd").startsWith(AVANTIS_SELECTORS.gasOracleGetL1Fee));

  // Wrong chainId fails closed!
  const wrongChainRpc = makeEvmRpc("https://eth.example.invalid", {
    fetchImpl: makeJsonFetchMock(async () => ({ result: "0x1" })),
  });
  await assert.rejects(
    () => scanAvantisBase({ rpc: wrongChainRpc, tradingContract: trading, ethPriceUsdWad: parseDecimalToBigInt("3000", 18) }),
    /CHAIN_ID_MISMATCH/,
  );
});

// =============================================================================
// 6. HALT Kill-Switch, Rolling Breaker Persistence, Runner & Disarmed Guard
// =============================================================================

test("createKeeperBreaker persists rolling revert-gas, enforces manual HALT, and fails closed on corrupt state", () => {
  const dir = makeTempDir("apex-keeper-breaker-");
  try {
    const statePath = path.join(dir, "breaker_state.json");
    const haltPath = path.join(dir, "HALT");
    let clock = 1_700_000_000_000;

    const b1 = createKeeperBreaker({
      statePath,
      haltPath,
      maxRollingGasUsd: "5.00",
      windowS: 3600,
      maxConsecutiveReverts: 3,
      now: () => clock,
    });
    assert.equal(b1.check().ok, true);

    // 2 reverts totaling $3.50 stay below $5 budget and below 3-streak
    b1.recordRevert({ gasUsdWad: parseDecimalToBigInt("2.00", 18), reason: "sim_drift_1" });
    b1.recordRevert({ gasUsdWad: parseDecimalToBigInt("1.50", 18), reason: "sim_drift_2" });
    assert.equal(b1.check().ok, true);
    assert.equal(b1.check().consecutiveReverts, 2);
    assert.equal(b1.check().rollingGasUsd, "3.5");

    // Reload from disk in a fresh instance -> state persists accurately!
    const b2 = createKeeperBreaker({
      statePath,
      haltPath,
      maxRollingGasUsd: "5.00",
      windowS: 3600,
      maxConsecutiveReverts: 3,
      now: () => clock,
    });
    assert.equal(b2.check().consecutiveReverts, 2);
    assert.equal(b2.check().rollingGasUsd, "3.5");

    // Success resets consecutive streak but preserves rolling window spend
    b2.recordSuccess();
    assert.equal(b2.check().consecutiveReverts, 0);
    assert.equal(b2.check().rollingGasUsd, "3.5");

    // Another $2.00 revert pushes rolling spend to $5.50 >= $5.00 -> trips HALT file on disk!
    const tripped = b2.recordRevert({ gasUsdWad: parseDecimalToBigInt("2.00", 18), reason: "sim_drift_3" });
    assert.equal(tripped.ok, false);
    assert.equal(tripped.halted, true);
    assert.equal(fs.existsSync(haltPath), true);
    assert.match(tripped.reason, /ROLLING_REVERT_GAS_EXCEEDED/);

    // Owner deletes HALT file -> resumes cleanly
    fs.unlinkSync(haltPath);
    assert.equal(b2.check().ok, true);

    // Manual operator HALT file immediately halts
    fs.writeFileSync(haltPath, "manual operator pause\n", "utf8");
    const manual = b2.check();
    assert.equal(manual.ok, false);
    assert.equal(manual.reason, "HALT_FILE_PRESENT");
    fs.unlinkSync(haltPath);

    // Corrupt breaker_state.json -> fails closed, writes HALT, and NEVER overwrites evidence!
    fs.writeFileSync(statePath, "{corrupt json!!!", "utf8");
    const bCorrupt = createKeeperBreaker({ statePath, haltPath, now: () => clock });
    const cStatus = bCorrupt.check();
    assert.equal(cStatus.ok, false);
    assert.match(cStatus.reason, /BREAKER_STATE_CORRUPT/);
    assert.equal(fs.existsSync(haltPath), true);
    assert.equal(fs.readFileSync(statePath, "utf8"), "{corrupt json!!!");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("KEEPER_LIVE_ARMED=0 never broadcasts; runner writes atomic status, rotates redacted logs, and coalesces", async () => {
  const dir = makeTempDir("apex-keeper-runner-");
  try {
    let broadcastCalls = 0;
    const broadcastSpy = async () => {
      broadcastCalls += 1;
      return { txHash: "0x00" };
    };

    // Default config MUST ship disarmed
    const cfg = loadRunnerConfig(
      {
        KEEPER_STATE_DIR: dir,
        KEEPER_LOG_MAX_BYTES: "200",
        KEEPER_LOG_MAX_FILES: "2",
        KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([
          { id: "usdc-pk", address: "0x9999999999999999999999999999999999999991", lpTokenAddress: "0x9999999999999999999999999999999999999992" },
        ]),
      },
      {},
    );
    assert.equal(cfg.liveArmed, false);
    assert.equal(LIVE_BROADCAST_CAPABLE, false);

    // Direct guard test: disarmed never calls broadcastFn, armed in Lane A ALSO never calls broadcastFn
    const d1 = await attemptBroadcastGuard({ opportunity: { poolId: "usdc-pk" }, liveArmed: false, broadcastFn: broadcastSpy });
    assert.equal(d1.broadcasted, false);
    assert.equal(d1.reason, "DISARMED_DRY_RUN_ONLY");
    const d2 = await attemptBroadcastGuard({ opportunity: { poolId: "usdc-pk" }, liveArmed: true, broadcastFn: broadcastSpy });
    assert.equal(d2.broadcasted, false);
    assert.equal(d2.reason, "LANE_A_DRY_RUN_ONLY_NO_LIVE_SIGNER");
    assert.equal(broadcastCalls, 0);

    // Run full keeper cycle with a profitable PegKeeperV2 opportunity -> SIMULATED_READY but ZERO broadcast!
    const blockTs = 1_700_050_000n;
    const ethRpc = makeEvmRpc("https://eth.example.invalid/v2/TOP_SECRET_RPC_KEY_999", {
      expectedChainId: 1,
      fetchImpl: makeJsonFetchMock(async (_url, body) => {
        if (body.method === "eth_chainId") return { result: "0x1" };
        if (body.method === "eth_getBlockByNumber") {
          return {
            result: {
              number: "0x1400100",
              hash: HEAD_HASH,
              timestamp: `0x${blockTs.toString(16)}`,
              baseFeePerGas: `0x${(8n * GWEI).toString(16)}`,
              gasLimit: "0x1c9c380",
            },
          };
        }
        if (body.method === "eth_call") {
          const tx = body.params[0];
          const oracle = chainlinkReply(tx, { updatedAtS: blockTs - 60n });
          if (oracle) return oracle;
          if (tx.to === MULTICALL3_ADDRESS.toLowerCase()) {
            return {
              result: encodeAggregate3Output([
                { success: true, returnData: `0x${padUint256(50n * WAD)}` },
                { success: true, returnData: `0x${padUint256(blockTs - 1200n)}` },
                { success: true, returnData: `0x${padUint256(900n)}` },
                { success: true, returnData: `0x${padUint256(100_000n * WAD)}` },
              ]),
            };
          }
          return { result: `0x${padUint256(50n * WAD)}` };
        }
        if (body.method === "eth_estimateGas") return { result: `0x${(200_000n).toString(16)}` };
        throw new Error(`unexpected ${body.method}`);
      }),
    });

    const out = await runKeeperCycle({
      config: cfg,
      ethRpc,
      broadcastFn: broadcastSpy,
      now: () => Number(blockTs) * 1000,
    });
    assert.equal(out.totalReady, 1);
    assert.equal(out.broadcastedCount, 0);
    assert.equal(broadcastCalls, 0);
    assert.equal(out.broadcastAttempts[0].reason, "DISARMED_DRY_RUN_ONLY");
    assert.equal(fs.existsSync(cfg.statusPath), true);
    assert.equal(fs.existsSync(cfg.eventsPath), true);

    // Verify status JSON & rotated events contain ZERO leaked secrets
    const statusText = fs.readFileSync(cfg.statusPath, "utf8");
    assert.ok(!statusText.includes("TOP_SECRET_RPC_KEY_999"));
    assert.equal(JSON.parse(statusText).totalReady, 1);

    // Append events past maxLogBytes (200 bytes) to confirm rotation + redaction
    appendRotatedEvent(
      cfg.eventsPath,
      { note: "rpc https://eth.example.invalid/v2/ANOTHER_SECRET_TOKEN_777 failed" },
      { maxBytes: 100, maxFiles: 2 },
    );
    assert.equal(fs.existsSync(`${cfg.eventsPath}.1`), true);
    const evText = fs.readFileSync(cfg.eventsPath, "utf8");
    assert.ok(!evText.includes("ANOTHER_SECRET_TOKEN_777"));
    assert.ok(evText.includes("https://eth.example.invalid/***"));

    // Coalesced loop collapses burst triggers into at most 2 runs (current + 1 queued)
    let releaseFirst;
    const firstGate = new Promise((r) => {
      releaseFirst = r;
    });
    let runs = 0;
    const loop = createCoalescedLoop(async () => {
      runs += 1;
      if (runs === 1) await firstGate;
    });
    const p1 = loop.trigger();
    loop.trigger();
    loop.trigger();
    loop.trigger();
    releaseFirst();
    await p1;
    assert.equal(runs, 2);
    assert.equal(loop.stats().coalesced, 1);

    // Verify fixed-point parsing & formatting helpers handle integers, decimals=0, and negatives cleanly
    assert.equal(parseDecimalToBigInt(10, 0), 10n);
    assert.equal(parseDecimalToBigInt(100, 0), 100n);
    assert.equal(parseDecimalToBigInt(0, 18), 0n);
    assert.equal(formatBigIntDecimal(-parseDecimalToBigInt("12.345", 18), 18, 4), "-12.345");
    assert.equal(BPS, 10_000n);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// =============================================================================
// 7. PR #8: Concurrent Promise.allSettled Scanning, WS newHeads & PGA Advisory
// =============================================================================

test("PR #8: runKeeperCycle scans PegKeeperV2, Sky, and Avantis concurrently via Promise.allSettled and isolates errors", async () => {
  const dir = makeTempDir("apex-keeper-conc-");
  try {
    let inFlight = 0;
    let peakInFlight = 0;
    const blockTs = 1_700_060_000n;
    const delay = (ms) => new Promise((r) => setTimeout(r, ms));

    const ethRpc = makeEvmRpc("https://eth.example.invalid", {
      expectedChainId: 1,
      now: () => Number(blockTs) * 1000,
      fetchImpl: makeJsonFetchMock(async (_url, body) => {
        inFlight += 1;
        peakInFlight = Math.max(peakInFlight, inFlight);
        try {
          await delay(30);
          if (body.method === "eth_chainId") return { result: "0x1" };
          if (body.method === "eth_getBlockByNumber") {
            return {
              result: {
                number: "0x1400200",
                hash: HEAD_HASH,
                timestamp: `0x${blockTs.toString(16)}`,
                baseFeePerGas: `0x${(8n * GWEI).toString(16)}`,
                gasLimit: "0x1c9c380",
              },
            };
          }
          if (body.method === "eth_call") {
            const tx = body.params[0];
            const oracle = chainlinkReply(tx, { updatedAtS: blockTs - 60n });
            if (oracle) return oracle;
            if (tx.to === MULTICALL3_ADDRESS.toLowerCase()) {
              // Sky Dog/Vat batch references dog address 0x6666...6661 -> throw to verify Promise.allSettled fault isolation
              if (tx.data.toLowerCase().includes("6666666666666666666666666666666666666661")) throw new Error("sky rpc timeout");
              return {
                result: encodeAggregate3Output([
                  { success: true, returnData: `0x${padUint256(50n * WAD)}` },
                  { success: true, returnData: `0x${padUint256(blockTs - 1200n)}` },
                  { success: true, returnData: `0x${padUint256(900n)}` },
                  { success: true, returnData: `0x${padUint256(100_000n * WAD)}` },
                ]),
              };
            }
            return { result: `0x${padUint256(50n * WAD)}` };
          }
          if (body.method === "eth_estimateGas") return { result: `0x${(200_000n).toString(16)}` };
          throw new Error(`unexpected ${body.method}`);
        } finally {
          inFlight -= 1;
        }
      }),
      retries: 0,
    });

    const baseRpc = makeEvmRpc("https://base.example.invalid", {
      expectedChainId: BASE_CHAIN_ID,
      fetchImpl: makeJsonFetchMock(async (_url, body) => {
        inFlight += 1;
        peakInFlight = Math.max(peakInFlight, inFlight);
        try {
          await delay(30);
          if (body.method === "eth_chainId") return { result: `0x${BASE_CHAIN_ID.toString(16)}` };
          if (body.method === "eth_getBlockByNumber") {
            return {
              result: {
                number: "0x1500200",
                hash: HEAD_HASH,
                timestamp: `0x${blockTs.toString(16)}`,
                baseFeePerGas: `0x${(5_000_000n).toString(16)}`,
                gasLimit: "0x3938700",
              },
            };
          }
          if (body.method === "eth_call") {
            const tx = body.params[0];
            const oracle = chainlinkReply(tx, { updatedAtS: blockTs - 30n });
            if (oracle) return oracle;
            if (tx.to === BASE_GAS_PRICE_ORACLE) return { result: `0x${padUint256(10_000_000_000_000n)}` };
            return { result: "0x" };
          }
          if (body.method === "eth_estimateGas") return { result: `0x${(250_000n).toString(16)}` };
          throw new Error(`unexpected ${body.method}`);
        } finally {
          inFlight -= 1;
        }
      }),
      retries: 0,
    });

    const cfg = loadRunnerConfig({
      KEEPER_LIVE_ARMED: "0",
      KEEPER_STATE_DIR: dir,
      KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([{ id: "pk-1", address: "0x9999999999999999999999999999999999999991", lpTokenAddress: "0x9999999999999999999999999999999999999992" }]),
      KEEPER_SKY_DOG_ADDRESS: "0x6666666666666666666666666666666666666661",
      KEEPER_SKY_VAT_ADDRESS: "0x6666666666666666666666666666666666666662",
      KEEPER_SKY_VAULTS_JSON: JSON.stringify([{ ilk: "ETH-A", urn: "0x6666666666666666666666666666666666666664" }]),
      KEEPER_AVANTIS_TRADING_ADDRESS: "0x8888888888888888888888888888888888888881",
      KEEPER_AVANTIS_TRADES_JSON: JSON.stringify([
        {
          tradeId: "base-tp-conc",
          trader: "0x8888888888888888888888888888888888888882",
          pairIndex: "0",
          tradeIndex: "2",
          market: "ETH/USD",
          side: "long",
          collateralUsdWad: (500n * WAD).toString(),
          notionalUsdWad: (5000n * WAD).toString(),
          openPriceUsdWad: (3000n * WAD).toString(),
          tpPriceUsdWad: (3350n * WAD).toString(),
          executionFeeUsdWad: parseDecimalToBigInt("1.20", 18).toString(),
        },
      ]),
      KEEPER_AVANTIS_ORACLE_QUOTES_JSON: JSON.stringify({
        "ETH/USD": { priceUsdWad: (3400n * WAD).toString(), publishTimeS: Number(blockTs) - 2, priceUpdateData: ["0xabcd"] },
      }),
    });

    // W62 B16 P2: the latency write is observation and runs only after the live money path has returned.
    let latencyFileAtExecute = null;
    const live = {
      execute: async () => {
        latencyFileAtExecute = fs.readdirSync(dir).filter((f) => f.startsWith("o1_measured_latency_"));
        return { planned: 0, broadcast: 0, results: [] };
      },
      statusFields: () => ({}),
    };
    const out = await runKeeperCycle({ config: cfg, ethRpc, baseRpc, live, now: () => Number(blockTs) * 1000 });
    assert.deepEqual(latencyFileAtExecute, [], "no O1 latency file is written before live.execute returns");
    assert.equal(out.scanConcurrency, "parallel_allSettled");
    assert.ok(peakInFlight >= 2, `expected concurrent RPC calls across keepers, got peakInFlight=${peakInFlight}`);
    assert.equal(out.keepers.curve_pegkeeper_v2.status, "ok");
    assert.equal(out.keepers.avantis_base.status, "ok");
    assert.equal(out.keepers.sky_bark_redo.status, "error");
    assert.equal(out.totalReady, 2);
    // W62 B16: fulfilled scans are timed into the per-chain O1 latency file; the errored Sky scan adds nothing. Both
    // fulfilled scans simulated a candidate, so each also adds one `detect_ms` sample; one sample is below the minimum,
    // so neither top-level key exists (O1 keeps ASSUMED).
    const ethLat = JSON.parse(fs.readFileSync(path.join(dir, "o1_measured_latency_ethereum.json"), "utf8"));
    const baseLat = JSON.parse(fs.readFileSync(path.join(dir, "o1_measured_latency_base.json"), "utf8"));
    assert.equal(ethLat.measurements.detect_ms_proxy_scan.count, 1);
    assert.equal(ethLat.measurements.detect_ms.count, 1);
    assert.equal(baseLat.measurements.detect_ms.count, 1);
    assert.ok(ethLat.measurements.detect_ms.max >= 25, "the 30 ms fake RPC delay is inside the measured scan");
    assert.equal("detect_ms" in ethLat, false);
    assert.equal("detect_ms_proxy_scan" in ethLat, false);
    assert.deepEqual(out.o1MeasuredLatency.ethereum, { ok: true, detectMs: null, samples: 1, proxyScanMs: null, proxySamples: 1 });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("W62 B16 P1-a: a cycle with no fulfilled scan still rewrites an existing O1 latency file so stale samples age out", async () => {
  const dir = makeTempDir("apex-keeper-o1-age-");
  try {
    const nowMs = 1_700_060_000_000;
    const fp = path.join(dir, "o1_measured_latency_ethereum.json");
    const staleAt = nowMs - 7 * 60 * 60 * 1000; // older than the 6 h sample window
    const stale = {
      schema: "apex.o1_measured_latency.v1", chain: "ethereum", asOfMs: staleAt, maxSampleAgeMs: 6 * 60 * 60 * 1000,
      detect_ms: 50,
      measurements: { detect_ms: { samples: Array.from({ length: 10 }, () => [staleAt, 50]), count: 10 } },
    };
    fs.writeFileSync(fp, JSON.stringify(stale), "utf8");
    // Every RPC call fails: the ETH/USD oracle is unreadable, so no scan is fulfilled this cycle.
    const ethRpc = makeEvmRpc("https://eth.example.invalid", {
      expectedChainId: 1,
      fetchImpl: makeJsonFetchMock(async () => {
        throw new Error("rpc down");
      }),
      retries: 0,
    });
    const cfg = loadRunnerConfig({
      KEEPER_LIVE_ARMED: "0",
      KEEPER_STATE_DIR: dir,
      KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([{ id: "pk-1", address: "0x9999999999999999999999999999999999999991", lpTokenAddress: "0x9999999999999999999999999999999999999992" }]),
    });
    const out = await runKeeperCycle({ config: cfg, ethRpc, now: () => nowMs });
    const doc = JSON.parse(fs.readFileSync(fp, "utf8"));
    assert.equal(doc.asOfMs, nowMs, "the file is refreshed every cycle the scan block runs");
    assert.equal("detect_ms" in doc, false, "the expired figure is gone, so O1 falls back to ASSUMED");
    assert.deepEqual(doc.measurements, {});
    assert.equal(out.o1MeasuredLatency.ethereum.ok, true);
    // No base file existed and no base sample arrived: nothing is created for it.
    assert.equal(fs.existsSync(path.join(dir, "o1_measured_latency_base.json")), false);
    assert.equal("base" in out.o1MeasuredLatency, false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("PR #8: WS newHeads trigger, PGA fee_advisory.json consumer, and KEEPER_LIVE_ARMED=1 exit 2", async () => {
  const dir = makeTempDir("apex-keeper-ws-pga-");
  try {
    // 1. Strict disarmed exit 2
    const errs = [];
    const codeArmed = await runKeeperMain(["--once", "--state-dir", dir], { KEEPER_LIVE_ARMED: "1" }, { stderr: { write: (s) => errs.push(s) } });
    assert.equal(codeArmed, 2);
    assert.match(errs.join(""), /LIVE_ARMED_REFUSED/);

    // 2. WS URL validation
    assert.throws(() => validateWsUrl("ws://remote.example.invalid/ws"), RangeError);
    assert.throws(() => validateWsUrl("wss://user:pass@remote.example.invalid/ws"), RangeError);
    assert.equal(validateWsUrl("ws://127.0.0.1:8546").loopback, true);

    // 3. PGA fee_advisory.json sealed consumer
    const nowMs = 1_795_737_600_000;
    const sortKeys = (x) => (Array.isArray(x) ? x.map(sortKeys) : x && typeof x === "object" ? Object.fromEntries(Object.keys(x).sort().map((k) => [k, sortKeys(x[k])])) : x);
    const body = {
      schema: PGA_ADVISORY_SCHEMA,
      mode: "live",
      armed: false,
      liveOrderCapable: false,
      halted: false,
      generatedAtMs: nowMs,
      validUntilMs: nowMs + 15_000,
      chains: {},
      fleetFastRead: {
        contractVersion: "1",
        schema: PGA_ADVISORY_SCHEMA,
        chains: {
          "1": { status: "OK", decision: "BID", gasWar: false, blockNumber: "22000100", nextBaseFeeWei: "10000000000", recommendedPriorityFeeWei: "500000000", recommendedMaxFeePerGasWei: "10500000000", wsRaceActive: true },
          "8453": { status: "OK", decision: "BID", gasWar: false, blockNumber: "25000100", nextBaseFeeWei: "20000000", recommendedPriorityFeeWei: "12000000", recommendedMaxFeePerGasWei: "32000000", wsRaceActive: false },
        },
      },
    };
    const sha256 = crypto.createHash("sha256").update(JSON.stringify(sortKeys(body))).digest("hex");
    const advPath = path.join(dir, "fee_advisory.json");
    fs.writeFileSync(advPath, JSON.stringify({ ...body, sha256 }));

    const ethAdv = readPgaFeeAdvisory({ filePath: advPath, chainId: 1, nowMs: nowMs + 1_000 });
    assert.equal(ethAdv.ok, true);
    assert.equal(ethAdv.maxPriorityFeePerGasWei, 500_000_000n);
    assert.equal(ethAdv.wsRaceActive, true);
    assert.equal(readPgaFeeAdvisory({ filePath: advPath, chainId: 1, nowMs: nowMs + 20_000 }).reason, "ADVISORY_EXPIRED");

    // Tampered seal fails closed
    const badPath = path.join(dir, "bad_advisory.json");
    fs.writeFileSync(badPath, JSON.stringify({ ...body, mode: "sample", sha256 }));
    assert.equal(readPgaFeeAdvisory({ filePath: badPath, chainId: 1, nowMs: nowMs + 1_000 }).reason, "ADVISORY_SHA256_MISMATCH");

    // 4. WS newHeads triggers coalesced scan in main() well before pollMs
    const sockets = [];
    class FakeWs {
      constructor(url) {
        this.url = url;
        this.sent = [];
        this.closed = false;
        this.listeners = new Map();
        sockets.push(this);
        queueMicrotask(() => this.emit("open", {}));
      }
      addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, []);
        this.listeners.get(type).push(fn);
      }
      send(s) { const m = JSON.parse(s); this.sent.push(m); if (m.method === "eth_chainId") queueMicrotask(() => this.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", id: m.id, result: "0x1" }) })); }
      emit(type, ev) { for (const fn of this.listeners.get(type) ?? []) fn(ev); }
      close() { this.closed = true; }
    }

    const lines = [];
    const t0 = Date.now();
    const runP = runKeeperMain(
      ["--poll-ms", "20000", "--state-dir", dir],
      { KEEPER_LIVE_ARMED: "0", KEEPER_ETH_WS_URLS: "wss://eth-ws.example.invalid/v2/WS_SECRET_999", KEEPER_PGA_ADVISORY_FILE: advPath },
      { WebSocketImpl: FakeWs, maxCycles: 2, now: () => nowMs + 1_000, stdout: { write: (s) => lines.push(s) }, stderr: { write: () => {} } },
    );
    await new Promise((r) => setTimeout(r, 25));
    assert.equal(sockets.length, 1);
    assert.equal(sockets[0].sent[0].method, "eth_chainId", "W68 round 3: the socket proves its chain first");
    assert.deepEqual(sockets[0].sent[1], { jsonrpc: "2.0", id: 1, method: "eth_subscribe", params: ["newHeads"] });
    // W68 round 2: an undated head is refused by the push gate (no fail-open), so the fixture head carries a fresh timestamp.
    sockets[0].emit("message", { data: JSON.stringify({ jsonrpc: "2.0", method: "eth_subscription", params: { result: { number: "0x1500001", timestamp: `0x${Math.floor((nowMs + 1_000) / 1000).toString(16)}` } } }) });
    const code = await runP;
    assert.equal(code, 0);
    assert.ok(Date.now() - t0 < 5_000, "WS newHeads woke runner immediately");
    assert.equal(sockets[0].closed, true);
    assert.ok(!lines.join("").includes("WS_SECRET_999"));
    const statusDoc = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    assert.equal(statusDoc.pgaAdvisory.ethereum.ok, true);
    assert.equal(statusDoc.pgaAdvisory.ethereum.appliedPriorityFeeWei, "500000000");

    // Direct createWsNewHeadsTrigger unit check
    const trig = createWsNewHeadsTrigger({ urls: [], env: { KEEPER_LIVE_ARMED: "0" } });
    assert.equal(trig.active, false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("Wave 49 S2-A: keepers_evm native_fleet_kernels (mc_erc4626_pendle_quote + mc_pga_nash_tip_wei) auto-load, fail-closed fallback & bit-exact parity", async () => {
  const E18 = 10n ** 18n;
  const vaultIn = { total_assets: 1_000_000n, total_supply: 999_000n, decimals_offset: 3n, assets_in: 12_345n, shares_in: 12_345n };

  // 1. APEX_NAPI_DISABLE=1 forces exact JS twins with NAPI_DISABLED
  const dis = await loadNativeKeeperKernels({ env: { KEEPER_LIVE_ARMED: "0", APEX_NAPI_DISABLE: "1" }, force: true });
  assert.equal(dis.nativeLoaded, false);
  assert.equal(dis.reason, "NAPI_DISABLED");

  const jsVault = quoteKeeperVaultErc4626(vaultIn);
  assert.equal(jsVault.engine, "js_twin");
  assert.equal(jsVault.preview_deposit, 12_344n);
  assert.equal(jsVault.preview_mint, 12_346n);

  const jsPga = solveKeeperPgaNashTipWei(E18, E18 / 100n, 3n, 10_000n, 9_000n);
  assert.equal(jsPga.engine, "js_twin");
  assert.equal(jsPga.tip_wei, 185_625_000_000_000_000n);
  assert.equal(jsPga.should_bid, true);
  assert.equal(jsPga.capped, false);

  // Negative EV fails closed with should_bid=false and tip_wei=0
  const negPga = solveKeeperPgaNashTipWei(100n, 1_001n, 5n, 5_000n, 9_000n);
  assert.equal(negPga.should_bid, false);
  assert.equal(negPga.tip_wei, 0n);
  assert.equal(negPga.net_ev_wei, -451n);

  // 2. Pre-PR-#438 missing exports -> NAPI_API_MISSING
  const pre = await loadNativeKeeperKernels({
    env: { KEEPER_LIVE_ARMED: "0" },
    importFn: async () => ({ nativeLoaded: true }),
    force: true,
  });
  assert.equal(pre.reason, "NAPI_API_MISSING");

  // 3. Unloaded post-PR-#438 -> NAPI_NATIVE_UNLOADED
  const unl = await loadNativeKeeperKernels({
    env: { KEEPER_LIVE_ARMED: "0" },
    importFn: async () => ({
      nativeLoaded: false,
      fleet_kernels_contract: () => null,
      mc_erc4626_pendle_quote: () => {},
      mc_pga_nash_tip_wei: () => {},
    }),
    force: true,
  });
  assert.equal(unl.reason, "NAPI_NATIVE_UNLOADED");

  // 4. Buggy native PGA failing startup self-parity -> NAPI_PARITY_MISMATCH
  const bad = await loadNativeKeeperKernels({
    env: { KEEPER_LIVE_ARMED: "0" },
    importFn: async () => ({
      nativeLoaded: true,
      fleet_kernels_contract: () => FLEET_KERNELS_CONTRACT,
      mc_erc4626_pendle_quote: (inp) => mcErc4626PendleQuoteTwin(inp),
      mc_pga_nash_tip_wei: (...args) => ({ ...mcPgaNashTipWeiTwin(...args), tip_wei: 123n }),
    }),
    force: true,
  });
  assert.equal(bad.nativeLoaded, false);
  assert.equal(bad.reason, "NAPI_PARITY_MISMATCH");

  // 5. Verified mock PR-#438 native addon -> both kernels active with 0 mismatches
  const good = await loadNativeKeeperKernels({
    env: { KEEPER_LIVE_ARMED: "0" },
    importFn: async () => ({
      nativeLoaded: true,
      fleet_kernels_contract: () => FLEET_KERNELS_CONTRACT,
      mc_erc4626_pendle_quote: (inp) => mcErc4626PendleQuoteTwin(inp),
      mc_pga_nash_tip_wei: (...args) => mcPgaNashTipWeiTwin(...args),
    }),
    crossCheck: true,
    force: true,
  });
  assert.equal(good.nativeLoaded, true);
  assert.equal(good.startupParityVerified, true);
  const sized = sizeKeeperVaultAndPgaBid({
    vaultInput: vaultIn,
    grossEvWei: E18,
    baseGasCostWei: E18 / 100n,
    competitorCount: 3n,
    inclusionProbBps: 10_000n,
    maxTipShareBps: 9_000n,
    env: { KEEPER_LIVE_ARMED: "0" },
  });
  assert.equal(sized.vaultQuote.engine, "rust_napi");
  assert.equal(sized.pgaBid.engine, "rust_napi");
  assert.equal(sized.recommendedTipWei, jsPga.tip_wei);
  assert.equal(sized.liveBroadcastCapable, false);
  assert.equal(nativeKeeperKernelsStatus().stats.parityMismatches, 0);

  // 6. Float refusal & armed refusal
  assert.throws(() => solveKeeperPgaNashTipWei(1e18, 0n, 1n, 10_000n, 5_000n), TypeError);
  await assert.rejects(() => loadNativeKeeperKernels({ env: { KEEPER_LIVE_ARMED: "1" }, force: true }), /LIVE_ARMED_REFUSED/);

  // Restore default loader state
  await loadNativeKeeperKernels({ env: { KEEPER_LIVE_ARMED: "0" }, force: true });
});

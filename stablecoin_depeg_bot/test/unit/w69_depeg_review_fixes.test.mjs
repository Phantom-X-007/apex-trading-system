// W69 (Lane B) stablecoin_depeg_bot: fixes for the cross-vendor review of head 3c888475. Offline: mocked EVM / RPC,
// generated test keys, no network.
//   P1-1  a forbidden algorithmic stable is refused by token ADDRESS, by the operator token allowlist (required to
//         arm since review round 2: see w69_depeg_review_round2.test.mjs), and by a symbol matcher that sees
//         unseparated wrapper spellings and Unicode look-alikes.
//   P1-2  STABLE_DEPEG_MIN_NET_PROFIT_USD = "0" is refused; an armed chain with no native USD price is refused.
//   P2-1  a plan whose chain id is not a validated number is never passed through as an L1.
//   P2-3  static PSM_DEX_ARB config maps decimals0 / decimals1; no decimals at all is refused.
//   plus  failed fee / capacity reads refuse the pool instead of defaulting.
// Positive controls: a healthy USDS / USDC depeg plan still reaches the signer and broadcasts on Ethereum and on Base.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { SEQUENCER_URL, armedEnv, createMockEvm as createMockEvmAt, headHashOf, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { scanBlockAt, twoScanHosts, twoSignerHosts } from "./two_provider_fixture.mjs";
import {
  assertDepegRouteTokens, buildDepegLivePlans, depegLiveSpec, depegRouteTokenAddresses, isBindableAtomicDepegRoute, loadDepegTokenAllowlist,
} from "../../depeg_live_plans.mjs";
import {
  applyDepegFlashloanSizing, buildConfig, gateDepegSignerFeeModels, depegPlanLegs, main, openDepegLive, runCycle,
} from "../../depeg_runner.mjs";
import { quoteSplitSwap } from "../../depeg_flashloan_optimizer.mjs";
import { evaluateCurveClmmArb, evaluatePsmDexArb, fetchClmmPoolOnChain, fetchCurvePoolOnChain, fetchPsmOnChain, scanStableDepegs } from "../../psm_depeg_scanner.mjs";
import {
  FORBIDDEN_TOKEN_ADDRESSES_BY_CHAIN, evaluateAtomicDepegRouteGate, isForbiddenAlgoSymbol, isForbiddenTokenAddress, normalizeStableSymbol,
} from "../../redemption_par_arb_gate.mjs";
import {
  FN_BALANCE_OF, FN_CURVE_A_PRECISE, FN_CURVE_FEE, FN_CURVE_GET_BALANCES, FN_CURVE_OFFPEG_FEE_MULT, FN_CURVE_STORED_RATES, FN_DECIMALS,
  FN_LIQUIDITY, FN_PSM_TIN, FN_PSM_TOUT, FN_SLOT0, WAD, abiDecode, abiEncode, createCircuitBreaker, isqrt, selector,
} from "../../rpc_safety.mjs";

const NOW = 1_800_000_000_000;
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const GWEI = 1_000_000_000n;
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe8e8);
const WETH_ETH = E.WRAPPED_NATIVE_BY_CHAIN[1];
const WETH_BASE = E.WRAPPED_NATIVE_BY_CHAIN[8453];
const USDC = A(0xa0);
const VAULT = A(0x31);
const PSM = A(0x3000);
const CLMM = A(0x2000);
const CURVE = A(0x1000);
const WORMHOLE_UST_ETH = "0xa693B19d2931d498c5B318dF961919BB4aee87a5"; // checksum case on purpose
const WORMHOLE_UST_AVAX = "0xb599c3590F42f8F995ECfa0f85D2980B76862fc1";
const DISARMED = { STABLE_DEPEG_LIVE_ARMED: "0" };
const enc = (t, v) => abiEncode(t, v);
const sqrtFor = (num, den) => isqrt((num << 192n) / den);
const big = (_, v) => (typeof v === "bigint" ? String(v) : v);

const atomicGate = (leg, legs = [leg, "USDC"]) => evaluateAtomicDepegRouteGate({
  asset: leg, legs, regime: "DEPEG_PANIC_ALERT", depegBp: 900n, netProfitUsdMicro: 5_000_000n, netMarginBps: 10n, env: DISARMED,
});

// ---------------------------------------------------------------------------------------------------------------
// P1-1 (c): symbols, defence in depth
// ---------------------------------------------------------------------------------------------------------------
const SEPARATED = ["UST", "ust", "UST.e", "UST-WORMHOLE", "axl_UST", "USTC:1", "bridged/UST", "UST 2", "UST_v2"];
const UNSEPARATED = [
  "wUST", "aUST", "axlUST", "USTpo", "WAMPL", "wAMPL", "anyUST", "bridgedUST", "ceUST", "lzUST", "USTv2", "UST2", "USTw", "wUSTC", "axlUSTC",
  "wIRON", "sUSDN", "wUSTv2", "aAMPL", "stUSDN", "wTITAN", "wBAC", "wESD", "sUSN",
];
const UNICODE = [
  ["\uFF35\uFF33\uFF34", "full-width UST"],
  ["\uFF35\uFF33\uFF34\uFF23", "full-width USTC"],
  ["\uFF57UST", "full-width w prefix"],
  ["U\u200BST", "zero-width space"],
  ["US\u200CT", "zero-width non-joiner"],
  ["U\u200DST", "zero-width joiner"],
  ["U\uFEFFST", "BOM"],
  ["U\u2060ST", "word joiner"],
  ["U\u00ADST", "soft hyphen"],
  ["\u0423ST", "Cyrillic U"],
  ["US\u0422", "Cyrillic T"],
  ["U\u0405T", "Cyrillic Dze"],
  ["US\u0301T", "combining accent"],
  ["USD\u0421", "USDC with a Cyrillic C: not plain ASCII, refused"],
  ["\u200B\u200C", "only invisible characters"],
];
const LEGIT_41 = [
  "USTB", "sUSDe", "USDe", "USDT", "USDT0", "USDT.e", "BUSD", "AUSD", "FRAXUSD", "USDS", "USDS.e", "crvUSD", "USDC", "USDC.e", "USDbC", "DAI",
  "GHO", "BOLD", "feUSD", "USDH", "USD0", "PYUSD", "RLUSD", "TUSD", "GUSD", "LUSD", "sUSD", "eUSD", "mkUSD", "DOLA", "MIM", "FRAX", "frxUSD",
  "USDM", "USDY", "OUSG", "BUIDL", "USD1", "USX", "FDUSD", "TRUST",
];
const LEGIT_EXTRA = ["crvUSD.e", "DAI.e", "USD0++", "s-USTB", "sDAI", "sUSDS", "wstUSR", "USDtb", "USTBL", "USDa", "WETH", "aUSDC", "sFRAX", "scrvUSD", "USR", "USDP"];

describe("P1-1 symbols: unseparated wrapper spellings and Unicode look-alikes of a forbidden stable are refused", () => {
  it("separator spellings stay refused", () => {
    for (const s of SEPARATED) {
      assert.equal(isForbiddenAlgoSymbol(s), true, s);
      assert.equal(atomicGate(s).accepted, false, s);
    }
  });

  it("the reviewer's unseparated real tickers (wUST, aUST, axlUST, USTpo, WAMPL, ...) are refused by matcher and atomic gate", () => {
    for (const s of UNSEPARATED) {
      assert.equal(isForbiddenAlgoSymbol(s), true, s);
      const g = atomicGate(s);
      assert.equal(g.accepted, false, s);
      assert.ok(g.reasons.includes("ALGORITHMIC_OR_UNBACKED_STABLECOIN_HARD_REFUSED"), s);
      assert.equal(g.hardKnifeCatchBlocked, true, s);
    }
  });

  it("the forbidden ticker is refused on any leg, not only the asset", () => {
    assert.equal(atomicGate("USDC", ["USDC", "USDS", "axlUST"]).accepted, false);
    assert.equal(atomicGate("USDS", ["USDS", "USDC"]).accepted, true);
  });

  it("full-width, zero-width and Cyrillic look-alikes are refused (NFKC, format characters stripped, non-ASCII fails closed)", () => {
    for (const [s, label] of UNICODE) {
      assert.equal(isForbiddenAlgoSymbol(s), true, label);
      assert.equal(atomicGate(s).accepted, false, label);
    }
    assert.equal(normalizeStableSymbol("\uFF35\uFF33\uFF34"), "UST");
    assert.equal(normalizeStableSymbol("U\u200BS\uFEFFT"), "UST");
    assert.equal(normalizeStableSymbol("US\u0422"), null);
    assert.equal(normalizeStableSymbol(" usds "), "USDS");
    assert.equal(normalizeStableSymbol(undefined), "");
  });

  it("scanner plus atomic gate at a 900 bp discount: wUST / axlUST / WAMPL / USTpo / anyUST never reach an accepted gate", async () => {
    for (const ticker of ["wUST", "axlUST", "WAMPL", "USTpo", "anyUST"]) {
      const opp = {
        opportunityId: `eth-${ticker.toLowerCase()}-usdc-psm`, routeKind: "PSM_DEX_ARB", chainName: "ethereum", chainId: 1, pair: `${ticker}/USDC`,
        protocolStable: ticker, reserveGem: "USDC", timestampMs: NOW - 1000,
        psm: { protocol: "SKY_LITE_PSM", tinBps: 0n, toutBps: 0n, reserveAvailableUsdMicro: 500_000n * 1_000_000n, redeemCapRemainingUsdMicro: 500_000n * 1_000_000n, mintCapRemainingUsdMicro: 0n, frozen: false },
        dex: { kind: "clmm_1bp", priceStableInGemWad: 910_000_000_000_000_000n, activeLiquidityWad: 40_000_000n * 10n ** 18n, feePips: 100n },
      };
      const scan = await scanStableDepegs({ opportunities: [opp], nowMs: NOW, cfg: { env: { APEX_NAPI_DISABLE: "1" } } });
      const plan = scan.plans[0];
      assert.ok(plan, `${ticker}: the scanner sizes it (the gate is the control)`);
      const g = evaluateAtomicDepegRouteGate({
        asset: ticker, legs: depegPlanLegs(plan), regime: plan.regime, depegBp: plan.depegBp, netProfitUsdMicro: plan.netProfitUsdMicro, netMarginBps: plan.netMarginBps, env: DISARMED,
      });
      assert.equal(g.accepted, false, ticker);
      assert.ok(g.reasons.includes("ALGORITHMIC_OR_UNBACKED_STABLECOIN_HARD_REFUSED"), ticker);
    }
  });

  it("over-blocking: the reviewer's 41 legitimate tickers (and more) still pass matcher and gate", () => {
    assert.equal(LEGIT_41.length, 41);
    const blocked = [...LEGIT_41, ...LEGIT_EXTRA].filter((s) => isForbiddenAlgoSymbol(s));
    assert.deepEqual(blocked, []);
    for (const s of LEGIT_41) assert.equal(atomicGate(s).accepted, true, s);
  });

  it("USDN / USN: the ticker cannot tell Neutrino from Noble or Noon, so the symbol layer refuses all of them", () => {
    for (const s of ["USDN", "USDN.e", "wUSDN", "sUSDN", "USN"]) assert.equal(isForbiddenAlgoSymbol(s), true, s);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P1-1 (a): token addresses, the primary control
// ---------------------------------------------------------------------------------------------------------------
const flashRoute = ({ chainId = 1, loanToken = USDC, profitToken = USDC, mid = VAULT, native = false } = {}) => ({
  chainId, path: "FLASH_STEPS", profitToken, ...(native ? { profitTokenIsNative: true } : { profitTokenDecimals: 6, profitTokenPriceUsd: "1" }),
  minProfit: "1000", flashUsdMicroToRaw: "1",
  flash: { kind: "AAVE", provider: A(0xaa), loanToken, amount: "FROM_PLAN" },
  steps: [
    { kind: "uniV3ExactInputSingle", router: A(0x33), tokenIn: loanToken, tokenOut: mid, fee: 100, recipient: "$EXECUTOR" },
    { kind: "erc4626Redeem", vault: mid, asset: profitToken, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
  ],
});
// Review round 2: the allowlist is required, so the default fixture names this file's legitimate tokens on each chain.
const FIXTURE_TOKENS = [USDC, VAULT, WETH_ETH, WETH_BASE];
const FIXTURE_ALLOWLIST = new Map([1, 8453, 43114].map((cid) => [cid, new Set(FIXTURE_TOKENS)]));
const build = (route, { chainId = 1, tokenAllowlist = FIXTURE_ALLOWLIST } = {}) => buildDepegLivePlans({
  plans: [{ opportunityId: "opp-1", chainId, routeKind: "CURVE_CLMM_ARB", pair: "USD1/USDC", optimalFlashUsdMicro: 50_000n * 1_000_000n, grossProfitUsdMicro: 500n * 1_000_000n }],
  acceptedIds: new Set(["opp-1"]), routes: new Map([["opp-1", route]]), executorByChain: new Map([[chainId, EXECUTOR]]), nativeUsdMicro: 3000n * 1_000_000n, tokenAllowlist,
});

describe("P1-1 addresses: a forbidden token is refused by address, whatever the pools file calls it", () => {
  it("the reviewer's case: Ethereum Wormhole UST labelled USD1 passes the symbol gate but builds no plan", () => {
    assert.equal(atomicGate("USD1").accepted, true, "the symbol is free text");
    const route = {
      chainId: 1, path: "FLASH_STEPS", profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000", flashUsdMicroToRaw: "1",
      flash: { kind: "AAVE", provider: A(0xaa), loanToken: USDC, amount: "FROM_PLAN" },
      steps: [
        { kind: "uniV3ExactInputSingle", router: A(0x33), tokenIn: USDC, tokenOut: WORMHOLE_UST_ETH.toLowerCase(), fee: 100, recipient: "$EXECUTOR" },
        { kind: "uniV3ExactInputSingle", router: A(0x34), tokenIn: WORMHOLE_UST_ETH.toLowerCase(), tokenOut: USDC, fee: 100, recipient: "$EXECUTOR" },
      ],
    };
    const out = build(route);
    assert.equal(out.plans.length, 0);
    assert.match(out.skipped[0].reason, /^FORBIDDEN_TOKEN_ADDRESS: .*0xa693b19d2931d498c5b318df961919bb4aee87a5 is a forbidden algorithmic stable on chain 1$/);
    assert.equal(isBindableAtomicDepegRoute(route, { executorByChain: new Map([[1, EXECUTOR]]), nativeUsdMicro: 3000n * 1_000_000n }), false, "it is not treated as an atomic route either");
  });

  it("refused in every position: loan token, profit token, a step's tokenIn / tokenOut, an erc4626 vault / asset, a PSM gem", () => {
    const routes = {
      loanToken: flashRoute({ loanToken: WORMHOLE_UST_ETH }),
      profitToken: flashRoute({ profitToken: WORMHOLE_UST_ETH }),
      "step token / vault": flashRoute({ mid: WORMHOLE_UST_ETH }),
      "psm gem": {
        chainId: 1, path: "BATCH_STEPS", profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000",
        steps: [
          { kind: "psmSellGem", psm: PSM, gem: WORMHOLE_UST_ETH, outToken: A(0xd5), usr: "$EXECUTOR", amountIn: "100000000000" },
          { kind: "curveExchange", pool: A(0x44), i: 1, j: 0, tokenIn: A(0xd5), tokenOut: USDC },
        ],
      },
    };
    for (const [where, route] of Object.entries(routes)) {
      const out = build(route);
      assert.equal(out.plans.length, 0, where);
      assert.match(out.skipped[0].reason, /^FORBIDDEN_TOKEN_ADDRESS/, where);
    }
    assert.equal(build(flashRoute()).plans.length, 1, "control: the same route without the forbidden token binds");
  });

  it("the set is per chain, lower case, and matches any letter case; malformed input fails closed", () => {
    for (const [chainId, set] of Object.entries(FORBIDDEN_TOKEN_ADDRESSES_BY_CHAIN)) {
      assert.ok(Number.isSafeInteger(Number(chainId)) && Number(chainId) > 0, chainId);
      for (const a of set) {
        assert.match(a, /^0x[0-9a-f]{40}$/, a);
        assert.equal(isForbiddenTokenAddress(Number(chainId), a.toUpperCase().replace("0X", "0x")), true, a);
      }
    }
    assert.equal(isForbiddenTokenAddress(1, WORMHOLE_UST_ETH), true);
    assert.equal(isForbiddenTokenAddress(43114, WORMHOLE_UST_AVAX), true);
    assert.equal(isForbiddenTokenAddress(1, WORMHOLE_UST_AVAX), false, "another chain's address is a different contract");
    assert.equal(isForbiddenTokenAddress(1, USDC), false);
    assert.equal(isForbiddenTokenAddress(8453, USDC), false, "a chain with no entries forbids nothing by address");
    for (const badChain of ["1", 1n, undefined, null, 0, -1, 1.5, NaN]) assert.equal(isForbiddenTokenAddress(badChain, USDC), true, String(badChain));
    for (const badAddr of [undefined, null, "", "0x", "UST", 5, `${USDC}00`]) assert.equal(isForbiddenTokenAddress(1, badAddr), true, String(badAddr));
    assert.equal(build(flashRoute({ chainId: 43114, mid: WORMHOLE_UST_AVAX }), { chainId: 43114 }).plans.length, 0);
  });

  it("depegRouteTokenAddresses reads the BUILT steps (vault, asset, gem, outToken), not only tokenIn / tokenOut fields", () => {
    const tokens = depegRouteTokenAddresses(flashRoute({ mid: WORMHOLE_UST_ETH }), { executor: EXECUTOR });
    assert.deepEqual([...tokens].sort(), [USDC, WORMHOLE_UST_ETH.toLowerCase()].sort());
    assert.throws(() => depegRouteTokenAddresses({ ...flashRoute(), profitToken: "USDC" }, { executor: EXECUTOR }), { code: "ROUTE_INVALID" });
    assert.throws(() => assertDepegRouteTokens({ ...flashRoute(), chainId: "x" }, { executor: EXECUTOR }), { code: "ROUTE_INVALID" });
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P1-1 (b): operator token allowlist (required since review round 2)
// ---------------------------------------------------------------------------------------------------------------
describe("P1-1 allowlist: STABLE_DEPEG_TOKEN_ALLOWLIST_JSON, when configured, is enforced by address and fails closed", () => {
  const allow = (obj) => loadDepegTokenAllowlist({ STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify(obj) });

  it("unset means not configured; set means only listed tokens bind, and a chain it does not name allows nothing", () => {
    assert.equal(loadDepegTokenAllowlist({}), null);
    assert.equal(loadDepegTokenAllowlist({ STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: "  " }), null);
    const full = allow({ 1: [USDC.toUpperCase().replace("0X", "0x"), VAULT] });
    assert.equal(build(flashRoute(), { tokenAllowlist: full }).plans.length, 1);
    const partial = build(flashRoute(), { tokenAllowlist: allow({ 1: [USDC] }) });
    assert.equal(partial.plans.length, 0);
    assert.match(partial.skipped[0].reason, new RegExp(`^TOKEN_NOT_ALLOWLISTED: .*${VAULT} is not on the chain 1 token allowlist$`));
    const otherChain = build(flashRoute(), { tokenAllowlist: allow({ 8453: [USDC, VAULT] }) });
    assert.match(otherChain.skipped[0].reason, /^TOKEN_NOT_ALLOWLISTED/);
    assert.match(build(flashRoute(), { tokenAllowlist: allow({}) }).skipped[0].reason, /^TOKEN_NOT_ALLOWLISTED/);
    assert.match(build(flashRoute(), { tokenAllowlist: "yes" }).skipped[0].reason, /^TOKEN_NOT_ALLOWLISTED/, "a malformed allowlist object allows nothing");
  });

  it("a malformed allowlist, or one that lists a forbidden token, is refused at load", () => {
    const bad = (raw) => assert.throws(() => loadDepegTokenAllowlist({ STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: raw }), { code: "TOKEN_ALLOWLIST_INVALID" }, raw);
    bad("{not json");
    bad("[]");
    bad('"x"');
    bad(JSON.stringify({ ethereum: [USDC] }));
    bad(JSON.stringify({ 0: [USDC] }));
    bad(JSON.stringify({ 1: USDC }));
    bad(JSON.stringify({ 1: ["USDC"] }));
    bad(JSON.stringify({ 1: [A(0)] }));
    bad(JSON.stringify({ 1: [USDC, WORMHOLE_UST_ETH] }));
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Armed harness (mock EVM): one cycle through openDepegLive, as depeg_runner main() runs it
// ---------------------------------------------------------------------------------------------------------------
// the OP-Stack GasPriceOracle is answered by the mock EVM (l1FeeUpperBoundWei) and read by the signer only
function executorCalls({ actual }) {
  return ({ to, data }) => {
    if (to !== EXECUTOR) return null;
    const minProfit = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
    return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
  };
}

function armed({ dir, chainId = 1, route, extra = {}, nativeUsd = "3000", routeKey = "opp-1" }) {
  const keyFile = writeKeyFile(dir);
  const modeExtra = chainId === 1
    ? { STABLE_DEPEG_SUBMIT_MODE_1: "relays" }
    : { [`STABLE_DEPEG_SUBMIT_MODE_${chainId}`]: "sequencer", [`STABLE_DEPEG_SEQUENCER_URLS_${chainId}`]: SEQUENCER_URL };
  return {
    ...armedEnv("STABLE_DEPEG", {
      keyFile, chainId, executor: EXECUTOR,
      extra: { ...twoSignerHosts(chainId), ...modeExtra, ...(nativeUsd === null ? {} : { STABLE_DEPEG_NATIVE_USD: nativeUsd }), STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify({ [chainId]: FIXTURE_TOKENS }), ...extra },
    }),
    STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify({ [routeKey]: route }),
  };
}

async function openLive({ dir, env, mock, cfg = null }) {
  const useCfg = cfg ?? buildConfig({ ...env, STABLE_DEPEG_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "s") });
  const armedConfig = S.resolveLiveArming(env, depegLiveSpec(env)).config;
  const breaker = createCircuitBreaker({ stateDir: useCfg.stateDir, ...useCfg.breaker, now: () => NOW });
  const live = await openDepegLive({ env, cfg: useCfg, armedConfig, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW });
  return { live, cfg: useCfg, armedConfig, breaker };
}

async function runLive({ chainId = 1, actual, l1Fee = null, route, extra = {}, nativeUsd = "3000" }) {
  const dir = tempDir();
  const mock = createMockEvm({ chainId, executor: EXECUTOR, baseFeeWei: GWEI / 100n, estimateGas: 250_000n, l1FeeUpperBoundWei: l1Fee ?? 1n, onCall: executorCalls({ actual }) });
  try {
    const env = armed({ dir, chainId, route, extra, nativeUsd });
    const { live, armedConfig } = await openLive({ dir, env, mock });
    try {
      const out = await live.execute({ plans: [{ opportunityId: "opp-1", chainId, optimalFlashUsdMicro: 1_000_000n, ...scanBlockAt(mock) }], acceptedIds: new Set(["opp-1"]) });
      return { out, mock, sent: mock.state.relayLog.length + mock.state.sequencerLog.length, floorWei: armedConfig.chains.get(chainId).minNetProfitWei };
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}
const nativeRoute = (chainId) => flashRoute({ chainId, loanToken: chainId === 1 ? WETH_ETH : WETH_BASE, profitToken: chainId === 1 ? WETH_ETH : WETH_BASE, native: true });

// ---------------------------------------------------------------------------------------------------------------
// P1-2: the live net-profit floor never falls back to 1 wei
// ---------------------------------------------------------------------------------------------------------------
describe("P1-2: a zero or unconvertible STABLE_DEPEG_MIN_NET_PROFIT_USD refuses instead of running at a 1 wei floor", () => {
  it("buildConfig: unset / empty is $2; \"0\" and \"0.00\" are BAD_CONFIG; negative and non-numeric still throw", () => {
    assert.equal(buildConfig({}).scanner.minNetProfitUsdMicro, 2_000_000n);
    assert.equal(buildConfig({ STABLE_DEPEG_MIN_NET_PROFIT_USD: "" }).scanner.minNetProfitUsdMicro, 2_000_000n);
    assert.equal(buildConfig({ STABLE_DEPEG_MIN_NET_PROFIT_USD: "0.000001" }).scanner.minNetProfitUsdMicro, 1n);
    assert.equal(buildConfig({ STABLE_DEPEG_MIN_NET_PROFIT_USD: "2.5" }).scanner.minNetProfitUsdMicro, 2_500_000n);
    for (const zero of ["0", "0.00", "00", "0.000000"]) {
      assert.throws(() => buildConfig({ STABLE_DEPEG_MIN_NET_PROFIT_USD: zero }), { code: "BAD_CONFIG" }, zero);
    }
    for (const junk of ["-1", "abc", "NaN", "Infinity", " "]) assert.throws(() => buildConfig({ STABLE_DEPEG_MIN_NET_PROFIT_USD: junk }), junk);
  });

  it("the reviewer's case: floor \"0\" with a $0.27 probed profit is never broadcast (was: broadcast at a 1 wei floor)", async () => {
    await assert.rejects(runLive({ actual: 100_000_000_000_000n, route: nativeRoute(1), extra: { STABLE_DEPEG_MIN_NET_PROFIT_USD: "0" } }), { code: "BAD_CONFIG" });
    // the same probe under the default $2 floor reaches the signer and is refused there
    const dflt = await runLive({ actual: 100_000_000_000_000n, route: nativeRoute(1) });
    assert.equal(dflt.sent, 0);
    assert.equal(dflt.out.results[0].outcome, "UNPROFITABLE");
    assert.match(dflt.out.results[0].reason, /^NET_BELOW_MIN/);
    assert.equal(dflt.floorWei, (2_000_000n * 10n ** 18n) / (3000n * 1_000_000n));
  });

  it("an armed session never opens on a config whose USD floor is not positive", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ chainId: 1, executor: EXECUTOR, onCall: executorCalls({ actual: 10n ** 18n }) });
    try {
      const env = armed({ dir, route: nativeRoute(1) });
      const cfg = buildConfig({ ...env, STABLE_DEPEG_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "s") });
      for (const floor of [0n, -1n, null, undefined, 2_000_000]) {
        await assert.rejects(openLive({ dir, env, mock, cfg: { ...cfg, scanner: { ...cfg.scanner, minNetProfitUsdMicro: floor } } }), { code: "BAD_CONFIG" }, String(floor));
      }
      assert.equal(mock.state.relayLog.length, 0);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("no native USD price: the armed start is refused, on Ethereum and on Base (was: native-profit routes ran at 1 wei)", async () => {
    for (const chainId of [1, 8453]) {
      await assert.rejects(
        runLive({ chainId, actual: 100_000_000_000_000n, l1Fee: 1_000n, route: nativeRoute(chainId), nativeUsd: null }),
        (e) => e.code === "BAD_CONFIG" && e.message.includes(`STABLE_DEPEG_NATIVE_USD_${chainId}`),
      );
    }
    // a price for another chain does not cover this one
    await assert.rejects(runLive({ chainId: 8453, actual: 10n ** 17n, l1Fee: 1_000n, route: nativeRoute(8453), nativeUsd: null, extra: { STABLE_DEPEG_NATIVE_USD_1: "3000" } }), { code: "BAD_CONFIG" });
    // the per-chain price alone is enough
    const ok = await runLive({ chainId: 8453, actual: 10n ** 17n, l1Fee: 1_000n, route: nativeRoute(8453), nativeUsd: null, extra: { STABLE_DEPEG_NATIVE_USD_8453: "3000" } });
    assert.equal(ok.out.broadcast, 1, JSON.stringify(ok.out.results, big));
  });

  it("main(): an armed start with no native USD price exits 2 (LIVE_ARMED_REFUSED) and sends nothing", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ chainId: 1, executor: EXECUTOR, onCall: executorCalls({ actual: 10n ** 18n }) });
    try {
      const env = { ...armed({ dir, route: nativeRoute(1), nativeUsd: null }), ...twoScanHosts(1), STABLE_DEPEG_STATE_DIR: path.join(dir, "s") };
      let text = "";
      const code = await main(["--once"], { env, loadDotenv: false, stdout: { write: (s) => { text += s; } }, live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] }, now: () => NOW });
      assert.equal(code, 2, text);
      assert.match(text, /LIVE_ARMED_REFUSED: live preflight failed \(BAD_CONFIG/);
      assert.equal(mock.state.relayLog.length, 0);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("control: under the default $2 floor a $5 USDC profit broadcasts and a $1.67 one does not", async () => {
    const hi = await runLive({ actual: 5_000_000n, route: flashRoute() });
    assert.equal(hi.out.broadcast, 1, JSON.stringify(hi.out.results, big));
    const lo = await runLive({ actual: 1_666_667n, route: flashRoute() });
    assert.equal(lo.sent, 0);
    assert.match(lo.out.results[0].reason, /^NET_BELOW_MIN/);
  });

  it("armed end to end: a route touching a forbidden address is skipped; the allowlist env is enforced and a bad one refuses the start", async () => {
    const bad = await runLive({ actual: 50_000_000n, route: flashRoute({ mid: WORMHOLE_UST_ETH }) });
    assert.equal(bad.sent, 0);
    assert.equal(bad.out.planned, 0);
    assert.match(bad.out.planSkips.at(-1).reason, /^FORBIDDEN_TOKEN_ADDRESS/);
    const listed = await runLive({ actual: 50_000_000n, route: flashRoute(), extra: { STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify({ 1: [USDC, VAULT] }) } });
    assert.equal(listed.out.broadcast, 1, JSON.stringify(listed.out.results, big));
    const unlisted = await runLive({ actual: 50_000_000n, route: flashRoute(), extra: { STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify({ 1: [USDC] }) } });
    assert.equal(unlisted.sent, 0);
    assert.match(unlisted.out.planSkips.at(-1).reason, /^TOKEN_NOT_ALLOWLISTED/);
    await assert.rejects(runLive({ actual: 50_000_000n, route: flashRoute(), extra: { STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: "{oops" } }), { code: "TOKEN_ALLOWLIST_INVALID" });
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P2-1: a malformed chain id is never an L1
// ---------------------------------------------------------------------------------------------------------------
describe("P2-1: gateDepegSignerFeeModels refuses a plan whose chain id is not a validated number", () => {
  it("\"8453\", 8453n, undefined, null, 0, -1, NaN and 1.5 are skipped CHAIN_ID_INVALID (were: passed through unpriced)", () => {
    const badIds = ["8453", 8453n, undefined, null, 0, -1, NaN, 1.5, "1", 1n];
    const plans = badIds.map((chainId, i) => ({ id: `stable_depeg:bad-${i}`, chainId, expectedProfitWei: 1000n }));
    const out = gateDepegSignerFeeModels(plans);
    assert.deepEqual(out.plans, []);
    assert.equal(out.skipped.length, badIds.length);
    for (const s of out.skipped) assert.match(s.reason, /^CHAIN_ID_INVALID/);
  });

  it("chains the signer has a fee model for pass unchanged (never priced here); the rest are skipped", () => {
    const ok = [1, 999, 43114, 8453, 42161].map((chainId) => ({ id: `stable_depeg:c-${chainId}`, chainId, expectedProfitWei: 900n }));
    const out = gateDepegSignerFeeModels([...ok, { id: "stable_depeg:xlayer", chainId: 196, expectedProfitWei: 900n }]);
    assert.equal(out.plans.length, ok.length);
    out.plans.forEach((p, i) => assert.equal(p, ok[i], "the same object: no bot-level deduction"));
    assert.deepEqual(out.skipped.map((s) => s.id), ["stable_depeg:xlayer"]);
    assert.match(out.skipped[0].reason, /^L2_L1_DATA_FEE_UNACCOUNTED/);
  });

  it("applyDepegFlashloanSizing: an unsized plan on chain id 0 / -1 / an unpriced chain is vetoed (was: accepted as an L1)", () => {
    for (const chainId of [0, -1, 196]) {
      const out = applyDepegFlashloanSizing({ plans: [{ opportunityId: "x", chainId }], acceptedIds: new Set(["x"]), sizing: {} });
      assert.equal(out.acceptedIds.has("x"), false, String(chainId));
      assert.equal(out.evaluations[0].status, "VETOED");
    }
    for (const chainId of [1, 8453, 42161]) {
      const ok = applyDepegFlashloanSizing({ plans: [{ opportunityId: "x", chainId }], acceptedIds: new Set(["x"]), sizing: {} });
      assert.equal(ok.acceptedIds.has("x"), true, String(chainId));
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P2-3: static PSM_DEX_ARB decimals
// ---------------------------------------------------------------------------------------------------------------
describe("P2-3: static PSM_DEX_ARB config maps decimals0 / decimals1 by stableIsToken0 and never assumes 18 / 6", () => {
  const staticOpp = (dex) => ({
    opportunityId: "static-psm", routeKind: "PSM_DEX_ARB", chainName: "ethereum", chainId: 1, pair: "USDS/USDC", protocolStable: "USDS", reserveGem: "USDC", timestampMs: NOW - 1000,
    psm: { protocol: "SKY_LITE_PSM", tinBps: 0n, toutBps: 0n, reserveAvailableUsdMicro: 1_500_000n * 1_000_000n, redeemCapRemainingUsdMicro: 1_500_000n * 1_000_000n, mintCapRemainingUsdMicro: 0n, frozen: false },
    dex: { kind: "clmm_1bp", activeLiquidityWad: 120_000_000n * WAD, feePips: 100n, ...dex },
  });
  // 6-decimal stable as token1 against an 18-decimal gem as token0, stable at a 38 bp discount
  const sqrt6v18 = sqrtFor(10_000n, 9_962n * 10n ** 12n);
  // 18-decimal stable as token1 against a 6-decimal gem as token0
  const sqrt18v6 = sqrtFor(10n ** 12n * 10_000n, 9_962n);

  it("the reviewer's case: 6-decimal stable / 18-decimal gem with decimals0 / decimals1 only prices 38 bp (was: threw out of range)", () => {
    const r = evaluatePsmDexArb(staticOpp({ sqrtPriceX96: sqrt6v18, decimals0: 18, decimals1: 6, stableIsToken0: false }), {}, NOW);
    assert.equal(r.status, "ACTIONABLE");
    assert.equal(r.depegBp, 38n);
    assert.equal(r.plan.direction, "REDEEM_VIA_PSM");
    const explicit = evaluatePsmDexArb(staticOpp({ sqrtPriceX96: sqrt6v18, decimalsStable: 6, decimalsGem: 18, stableIsToken0: false }), {}, NOW);
    assert.equal(explicit.plan.dexStablePriceInGemWad, r.plan.dexStablePriceInGemWad);
    assert.equal(explicit.plan.netProfitUsdMicro, r.plan.netProfitUsdMicro);
  });

  it("both token orders and both spellings agree; decimalsStable / decimalsGem win over decimals0 / decimals1", () => {
    const t1 = evaluatePsmDexArb(staticOpp({ sqrtPriceX96: sqrt18v6, decimals0: 6, decimals1: 18, stableIsToken0: false }), {}, NOW);
    const t0 = evaluatePsmDexArb(staticOpp({ sqrtPriceX96: sqrtFor(9_962n, 10_000n * 10n ** 12n), decimals0: 18, decimals1: 6 }), {}, NOW);
    assert.equal(t1.depegBp, 38n);
    assert.equal(t0.depegBp, 38n);
    assert.equal(t1.plan.direction, "REDEEM_VIA_PSM");
    assert.equal(t0.plan.direction, "REDEEM_VIA_PSM");
    const wins = evaluatePsmDexArb(staticOpp({ sqrtPriceX96: sqrt18v6, decimalsStable: 18, decimalsGem: 6, decimals0: 0, decimals1: 0, stableIsToken0: false }), {}, NOW);
    assert.equal(wins.depegBp, 38n);
  });

  it("no decimals in either form is refused (was: 18 / 6 assumed); a static price needs none", () => {
    assert.throws(() => evaluatePsmDexArb(staticOpp({ sqrtPriceX96: sqrt18v6, stableIsToken0: false }), {}, NOW), { code: "INVALID_INPUT" });
    assert.throws(() => evaluatePsmDexArb(staticOpp({ sqrtPriceX96: sqrt18v6, decimals0: 6, stableIsToken0: false }), {}, NOW), { code: "INVALID_INPUT" });
    assert.throws(() => evaluatePsmDexArb(staticOpp({ sqrtPriceX96: sqrt18v6, decimalsStable: 18, decimalsGem: "6" }), {}, NOW), { code: "INVALID_INPUT" });
    const priced = evaluatePsmDexArb(staticOpp({ priceStableInGemWad: 996_200_000_000_000_000n }), {}, NOW);
    assert.equal(priced.depegBp, 38n);
  });

  it("static CURVE_CLMM_ARB: a sqrtPriceX96 without CLMM decimals is refused (was: 6 / 6 assumed)", () => {
    const opp = (clmm) => ({
      opportunityId: "static-curve", routeKind: "CURVE_CLMM_ARB", chainName: "ethereum", chainId: 1, pair: "USDC/USDT", tokenA: "USDC", tokenB: "USDT", timestampMs: NOW - 1000,
      curve: { xp: [50_000_000n * WAD, 50_000_000n * WAD], amp: 200_000n, fee1e10: 1_000_000n, offpegFeeMultiplier: 20_000_000_000n },
      clmm: { sqrtPriceX96: sqrtFor(9_970n, 10_000n), activeLiquidityWad: 6_000_000_000n * WAD, feePips: 100n, ...clmm },
    });
    assert.throws(() => evaluateCurveClmmArb(opp({}), {}, NOW), { code: "INVALID_INPUT" });
    assert.equal(typeof evaluateCurveClmmArb(opp({ decimalsA: 6, decimalsB: 6 }), {}, NOW).status, "string");
    assert.equal(evaluateCurveClmmArb(opp({ decimals0: 6, decimals1: 6 }), {}, NOW).status, evaluateCurveClmmArb(opp({ decimalsA: 6, decimalsB: 6 }), {}, NOW).status);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Failed reads that feed a price or a capacity refuse the pool
// ---------------------------------------------------------------------------------------------------------------
describe("a failed fee / capacity read refuses the pool instead of defaulting", () => {
  /** Multicall3 mock: `fail` holds "<target>:<selector>" keys whose call reverts. */
  const rpcWith = (fail = new Set(), chainId = 1) => ({
    chainId, // chain-pinned, as makeFailoverRpc: a pool is hydrated only from an RPC on its own chain
    async call(method, params) {
      // the live_harness mock's head (20,000,000 and its hash): a scanned plan carries this block to signerHeadGate
      if (method === "eth_getBlockByNumber") return { number: "0x1312d00", hash: headHashOf(20_000_000n), timestamp: `0x${BigInt(NOW / 1000).toString(16)}`, baseFeePerGas: "0x3b9aca00" };
      if (method === "eth_maxPriorityFeePerGas") return "0x5f5e100";
      const [rows] = abiDecode([{ array: { tuple: ["address", "bool", "bytes"] } }], `0x${params[0].data.slice(10)}`);
      return enc([{ array: { tuple: ["bool", "bytes"] } }], [rows.map(([t, , d]) => {
        const s = d.slice(0, 10);
        if (fail.has(`${t}:${s}`)) return [false, "0x"];
        let a = null;
        if (t === CURVE && s === FN_CURVE_A_PRECISE.selector) a = enc(["uint256"], [200_000n]);
        else if (t === CURVE && s === FN_CURVE_FEE.selector) a = enc(["uint256"], [1_000_000n]);
        else if (t === CURVE && s === FN_CURVE_OFFPEG_FEE_MULT.selector) a = enc(["uint256"], [20_000_000_000n]);
        else if (t === CURVE && s === FN_CURVE_GET_BALANCES.selector) a = enc(["uint256[]"], [[50_000_000n * 10n ** 6n, 50_000_000n * 10n ** 6n]]);
        else if (t === CURVE && s === FN_CURVE_STORED_RATES.selector) a = enc(["uint256[]"], [[10n ** 30n, 10n ** 30n]]);
        else if (t === CLMM && s === FN_SLOT0.selector) a = enc(["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"], [sqrtFor(10n ** 12n * 10_000n, 9_962n), 0n, 0n, 0n, 0n, 0n, true]);
        else if (t === CLMM && s === FN_LIQUIDITY.selector) a = enc(["uint128"], [120_000_000n * 10n ** 12n]);
        else if (t === CLMM && s === selector("fee()")) a = enc(["uint24"], [500n]);
        else if (t === CLMM && s === selector("token0()")) a = enc(["address"], [A(0xd0)]);
        else if (t === CLMM && s === selector("token1()")) a = enc(["address"], [A(0xd1)]);
        else if (t === A(0xd0) && s === FN_DECIMALS.selector) a = enc(["uint8"], [6n]);
        else if (t === A(0xd1) && s === FN_DECIMALS.selector) a = enc(["uint8"], [18n]);
        else if (t === PSM && (s === FN_PSM_TIN.selector || s === FN_PSM_TOUT.selector)) a = enc(["uint256"], [0n]);
        else if (t === USDC && s === FN_BALANCE_OF.selector) a = enc(["uint256"], [1_500_000n * 10n ** 6n]);
        return [a !== null, a ?? "0x"];
      })]);
    },
  });
  const psmCfg = { address: PSM, gemAddress: USDC, pocketAddress: A(0xc0), gemDecimals: 6 };

  it("Curve offpeg_fee_multiplier(): a failed read refuses (was: 0); a pre-NG pool configures it explicitly", async () => {
    assert.equal((await fetchCurvePoolOnChain(rpcWith(), { poolAddress: CURVE })).offpegFeeMultiplier, 20_000_000_000n);
    const failed = rpcWith(new Set([`${CURVE}:${FN_CURVE_OFFPEG_FEE_MULT.selector}`]));
    await assert.rejects(fetchCurvePoolOnChain(failed, { poolAddress: CURVE }), { code: "RPC_POOL_READ_FAILED" });
    assert.equal((await fetchCurvePoolOnChain(failed, { poolAddress: CURVE, offpegFeeMultiplier: 0 })).offpegFeeMultiplier, 0n);
    assert.equal((await fetchCurvePoolOnChain(failed, { poolAddress: CURVE, offpegFeeMultiplier: "50000000000" })).offpegFeeMultiplier, 50_000_000_000n);
    await assert.rejects(fetchCurvePoolOnChain(failed, { poolAddress: CURVE, offpegFeeMultiplier: -1 }), { code: "INVALID_INPUT" });
  });

  it("CLMM fee(): a failed read refuses (was: 1 bp); only a configured feePips stands in", async () => {
    assert.equal((await fetchClmmPoolOnChain(rpcWith(), { poolAddress: CLMM, decimals0: 6, decimals1: 18 })).feePips, 500n);
    const failed = () => rpcWith(new Set([`${CLMM}:${selector("fee()")}`]));
    await assert.rejects(fetchClmmPoolOnChain(failed(), { poolAddress: CLMM, decimals0: 6, decimals1: 18 }), { code: "RPC_POOL_READ_FAILED" });
    assert.equal((await fetchClmmPoolOnChain(failed(), { poolAddress: CLMM, decimals0: 6, decimals1: 18, feePips: 3000 })).feePips, 3000n);
  });

  it("LitePSM balanceOf(pocket): a failed read refuses (was: the static configured reserve); gem decimals are never assumed", async () => {
    assert.equal((await fetchPsmOnChain(rpcWith(), psmCfg)).reserveAvailableUsdMicro, 1_500_000n * 1_000_000n);
    const failed = rpcWith(new Set([`${USDC}:${FN_BALANCE_OF.selector}`]));
    await assert.rejects(fetchPsmOnChain(failed, { ...psmCfg, reserveAvailableUsdMicro: 999_000n * 1_000_000n }), { code: "RPC_PSM_READ_FAILED" });
    await assert.rejects(fetchPsmOnChain(rpcWith(), { address: PSM, gemAddress: USDC, pocketAddress: A(0xc0) }), { code: "INVALID_INPUT" });
    // no pocket to read: the operator's static reserve is the only source and still applies
    const staticOnly = await fetchPsmOnChain(rpcWith(), { address: PSM, reserveAvailableUsdMicro: 999_000n * 1_000_000n });
    assert.equal(staticOnly.reserveAvailableUsdMicro, 999_000n * 1_000_000n);
  });

  it("flashloan optimizer: a CLMM venue priced in WAD needs its token decimals (was: 6 / 6 assumed)", () => {
    const venue = { id: "clmm", kind: "CLMM", activeLiquidityWad: 10_000_000n * WAD, price0In1Wad: WAD, feePips: 100n };
    assert.throws(() => quoteSplitSwap({ amountIn: 1_000_000n, venues: [venue] }), { code: "INVALID_INT" });
    assert.throws(() => quoteSplitSwap({ amountIn: 1_000_000n, venues: [{ ...venue, decimals0: 6 }] }), { code: "INVALID_INT" });
    const ok = quoteSplitSwap({ amountIn: 1_000_000n, venues: [{ ...venue, decimals0: 6, decimals1: 6 }] });
    assert.ok(ok !== null && ok.totalOut > 0n);
  });

  // -------------------------------------------------------------------------------------------------------------
  // Positive end to end: a healthy USDS / USDC depeg plan reaches the signer and broadcasts on Ethereum and on Base
  // -------------------------------------------------------------------------------------------------------------
  async function runCycleArmed({ chainName, chainId, l1Fee, extra = {} }) {
    const dir = tempDir();
    const id = `${chainName}-usds-usdc`;
    const mock = createMockEvm({ chainId, executor: EXECUTOR, baseFeeWei: 10_000_000n, estimateGas: 250_000n, l1FeeUpperBoundWei: l1Fee ?? 1n, onCall: executorCalls({ actual: 25_000_000n }) });
    try {
      const env = armed({ dir, chainId, route: flashRoute({ chainId }), routeKey: id, extra });
      const cfg = buildConfig({ ...env, STABLE_DEPEG_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "s") });
      cfg.opportunities = [{
        opportunityId: id, routeKind: "PSM_DEX_ARB", chainName, chainId, pair: "USDS/USDC", protocolStable: "USDS", reserveGem: "USDC", onChain: true,
        psm: psmCfg, dex: { kind: "clmm_1bp", poolAddress: CLMM, stableIsToken0: false },
      }];
      const { live, breaker } = await openLive({ dir, env, mock, cfg });
      try {
        const doc = await runCycle({ cfg, now: () => NOW, cycle: 1, breaker, rpcByChain: new Map([[chainName, rpcWith(new Set(), chainId)]]), live });
        return { doc, sent: mock.state.relayLog.length + mock.state.sequencerLog.length };
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }

  it("Ethereum (relays): scanned, accepted by the atomic gate, bound, signed and broadcast", async () => {
    const { doc, sent } = await runCycleArmed({ chainName: "ethereum", chainId: 1, l1Fee: null });
    assert.equal(doc.scanner.plans.length, 1);
    assert.equal(doc.nextgenRedemptionParArb.acceptedCount, 1);
    assert.equal(doc.liveExecution.broadcast, 1, JSON.stringify(doc.liveExecution, big));
    assert.equal(doc.liveExecution.results[0].outcome, "BROADCAST");
    assert.ok(sent >= 1);
  });

  it("Base (sequencer, L1 data fee priced): scanned, accepted, bound, signed and broadcast", async () => {
    const { doc, sent } = await runCycleArmed({ chainName: "base", chainId: 8453, l1Fee: 50_000_000_000_000n });
    assert.equal(doc.scanner.plans.length, 1);
    assert.equal(doc.nextgenRedemptionParArb.acceptedCount, 1);
    assert.equal(doc.liveExecution.broadcast, 1, JSON.stringify(doc.liveExecution, big));
    assert.equal(doc.liveExecution.results[0].outcome, "BROADCAST");
    assert.equal(sent, 1);
  });

  it("the same Base plan with a token allowlist that names its tokens still broadcasts; one that omits a token does not", async () => {
    const ok = await runCycleArmed({ chainName: "base", chainId: 8453, l1Fee: 50_000_000_000_000n, extra: { STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify({ 8453: [USDC, VAULT] }) } });
    assert.equal(ok.doc.liveExecution.broadcast, 1, JSON.stringify(ok.doc.liveExecution, big));
    const no = await runCycleArmed({ chainName: "base", chainId: 8453, l1Fee: 50_000_000_000_000n, extra: { STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify({ 8453: [USDC] }) } });
    assert.equal(no.sent, 0);
    assert.equal(no.doc.liveExecution.broadcast, 0);
  });
});

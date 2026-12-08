// W69 (Lane B) stablecoin_depeg_bot: fixes for the cross-vendor re-review of head 7b1c576d. Offline: mocked EVM / RPC,
// generated test keys, no network.
//
// The control: an algorithmic stablecoin's collapse must never be traded as a depeg arbitrage. Two earlier fixes
// inspected whatever tokens a route happened to show and refused known-bad ones; both were bypassed by a step kind that
// does not show its tokens. The rule is now positive:
//   1. a token allowlist is required to arm (and nothing binds without one);
//   2. a live route may only use step kinds whose every token operand is named and checked;
//   3. a token operand that is missing, zero or not an address refuses the route (never skipped).
//
//   P0-1  `kind: "raw"` (pre-encoded UniV3 exactInput through Wormhole UST) is refused.
//   P0-2  `v4Swap` / `v4Sync` (currencies inside calldata) are refused, with `v4Take` / `v4Settle`.
//   P1-1  an omitted or zero tokenOut / gem / asset on a structured step refuses the route.
//   P1-2  an armed start on a chain with no allowlist entry is BAD_CONFIG (Base, HyperEVM, X Layer, Plasma included).
//   P2-1  stacked wrapper tags (wsUST, axlwUST, USTv2po, wUSTwhv2, ...) are refused by the symbol matcher.
//   P2-2  a configured CLMM feePips of "", "   ", -100 or >= 100 % refuses the pool when fee() is unreadable.
//   plus  route.chainId is validated strictly (true, "0x1", " 1 " are refused).
// Positive controls: with a correct allowlist a healthy USDS / USDC plan reaches the signer and broadcasts on Ethereum
// and on Base for every allowed step kind.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { SEQUENCER_URL, armedEnv, createMockEvm as createMockEvmAt, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { scanBlockAt, twoScanHosts, twoSignerHosts } from "./two_provider_fixture.mjs";
import * as P from "../../depeg_live_plans.mjs";
import { buildConfig, main, openDepegLive } from "../../depeg_runner.mjs";
import { fetchClmmPoolOnChain, fetchCurvePoolOnChain } from "../../psm_depeg_scanner.mjs";
import { FORBIDDEN_TOKEN_ADDRESSES_BY_CHAIN, evaluateAtomicDepegRouteGate, isForbiddenAlgoSymbol } from "../../redemption_par_arb_gate.mjs";
import {
  FN_CURVE_A_PRECISE, FN_CURVE_FEE, FN_CURVE_GET_BALANCES, FN_CURVE_OFFPEG_FEE_MULT, FN_CURVE_STORED_RATES, FN_LIQUIDITY, FN_SLOT0,
  abiDecode, abiEncode, createCircuitBreaker, isqrt, selector,
} from "../../rpc_safety.mjs";

const NOW = 1_800_000_000_000;
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const GWEI = 1_000_000_000n;
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const ZERO = A(0);
const EXECUTOR = A(0xe8e8);
const USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48";
const USDS = "0xdc035d45d973e3ec169d2276ddab16f1e407384f";
const SUSDS = "0xa3931d71877c0e7a3148cb7eb4463524fec27fbd";
const OTHER = A(0x7777);
const WORMHOLE_UST = "0xa693B19d2931d498c5B318dF961919BB4aee87a5"; // checksum case on purpose
const UST = WORMHOLE_UST.toLowerCase();
const ROUTER = A(0x3333);
const POOL_MGR = A(0x4444);
const PSM = A(0x3000);
const CURVE = A(0x1000);
const CLMM = A(0x2000);
const FLUID = A(0x5000);
const AAVE = A(0xaa);
const DISARMED = { STABLE_DEPEG_LIVE_ARMED: "0" };
const big = (_, v) => (typeof v === "bigint" ? String(v) : v);
const allowJson = (obj) => JSON.stringify(obj);
const allowMap = (obj) => P.loadDepegTokenAllowlist({ STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: allowJson(obj) });
const STABLES = [USDC, USDS, SUSDS];

const usd6 = { profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000" };
const flashOf = (steps, { chainId = 1, loanToken = USDC, profit = usd6 } = {}) => ({
  chainId, path: "FLASH_STEPS", ...profit, flashUsdMicroToRaw: "1", flash: { kind: "AAVE", provider: AAVE, loanToken, amount: "FROM_PLAN" }, steps,
});
const batchOf = (steps, { chainId = 1, profit = usd6 } = {}) => ({ chainId, path: "BATCH_STEPS", ...profit, steps });

function buildOne(route, { chainId = 1, tokenAllowlist = allowMap({ [chainId]: STABLES }) } = {}) {
  return P.buildDepegLivePlans({
    plans: [{ opportunityId: "opp-1", chainId, routeKind: "PSM_DEX_ARB", pair: "USDS/USDC", optimalFlashUsdMicro: 50_000n * 1_000_000n, grossProfitUsdMicro: 500n * 1_000_000n }],
    acceptedIds: new Set(["opp-1"]), routes: new Map([["opp-1", route]]), executorByChain: new Map([[chainId, EXECUTOR]]), nativeUsdMicro: 3000n * 1_000_000n, tokenAllowlist,
  });
}
const refusal = (route, opts) => {
  const out = buildOne(route, opts);
  assert.equal(out.plans.length, 0, "no plan is built");
  return out.skipped[0].reason;
};
const bindable = (route, { chainId = 1, tokenAllowlist = allowMap({ [chainId]: STABLES }) } = {}) =>
  P.isBindableAtomicDepegRoute(route, { executorByChain: new Map([[chainId, EXECUTOR]]), nativeUsdMicro: 3000n * 1_000_000n, tokenAllowlist });

// ---------------------------------------------------------------------------------------------------------------
// Armed harness (mock EVM): the route goes through openDepegLive().execute() exactly as depeg_runner main() runs it
// ---------------------------------------------------------------------------------------------------------------
// the OP-Stack GasPriceOracle is answered by the mock EVM (l1FeeUpperBoundWei) and read by the signer only
function executorCalls({ actual }) {
  return ({ to, data }) => {
    if (to !== EXECUTOR) return null;
    const minProfit = data.slice(0, 10) === E.V3_SELECTORS.executeFlashSteps
      ? E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6]
      : E.abiDecode([`${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[2];
    return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
  };
}

function armedEnvFor({ dir, chainId, route, allowlist }) {
  const keyFile = writeKeyFile(dir);
  const mode = chainId === 1
    ? { STABLE_DEPEG_SUBMIT_MODE_1: "relays" }
    : { [`STABLE_DEPEG_SUBMIT_MODE_${chainId}`]: "sequencer", [`STABLE_DEPEG_SEQUENCER_URLS_${chainId}`]: SEQUENCER_URL };
  return {
    ...armedEnv("STABLE_DEPEG", {
      keyFile, chainId, executor: EXECUTOR,
      extra: { ...twoSignerHosts(chainId), ...mode, STABLE_DEPEG_NATIVE_USD: "3000", ...(allowlist === undefined ? {} : { STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: typeof allowlist === "string" ? allowlist : allowJson(allowlist) }) },
    }),
    STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify({ "opp-1": route }),
  };
}

/** One armed cycle. `allowlist`: the STABLE_DEPEG_TOKEN_ALLOWLIST_JSON object (undefined = the variable is not set). */
async function runArmed(route, { chainId = 1, allowlist, actual = 50_000_000n } = {}) {
  const dir = tempDir();
  const l1Fee = chainId === 1 ? null : 50_000_000_000_000n;
  const mock = createMockEvm({ chainId, executor: EXECUTOR, baseFeeWei: GWEI / 100n, estimateGas: 250_000n, l1FeeUpperBoundWei: l1Fee ?? 1n, onCall: executorCalls({ actual }) });
  const sent = () => mock.state.relayLog.length + mock.state.sequencerLog.length;
  try {
    const env = armedEnvFor({ dir, chainId, route, allowlist });
    const cfg = buildConfig({ ...env, STABLE_DEPEG_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "s") });
    const armedConfig = S.resolveLiveArming(env, P.depegLiveSpec(env)).config;
    const breaker = createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
    let live;
    try {
      live = await openDepegLive({ env, cfg, armedConfig, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW });
    } catch (err) {
      return { refusedStart: err, sent: sent(), signerReads: mock.state.readLog.length };
    }
    try {
      const out = await live.execute({ plans: [{ opportunityId: "opp-1", chainId, optimalFlashUsdMicro: 1_000_000n, ...scanBlockAt(mock) }], acceptedIds: new Set(["opp-1"]) });
      return { out, sent: sent(), atomic: live.isAtomicRoute("opp-1") };
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}
const assertNeverSent = (r, reasonRe, label) => {
  assert.equal(r.refusedStart, undefined, `${label}: the armed start itself is fine (the allowlist is configured)`);
  assert.equal(r.out.planned, 0, label);
  assert.equal(r.out.broadcast, 0, label);
  assert.equal(r.sent, 0, label);
  assert.equal(r.atomic, false, `${label}: not counted as an atomic route either`);
  assert.match(r.out.planSkips.at(-1).reason, reasonRe, label);
};

// ---------------------------------------------------------------------------------------------------------------
// The reviewer's routes
// ---------------------------------------------------------------------------------------------------------------
const exactInputPath = `0x${USDC.slice(2)}000064${UST.slice(2)}000064${USDC.slice(2)}`;
const exactInputCalldata = E.encodeFunctionCall("exactInput((bytes,address,uint256,uint256))", [[exactInputPath, EXECUTOR, 1n, 0n]]);
const rawUstRoute = flashOf([{ kind: "raw", target: ROUTER, tokenIn: USDC, tokenOut: USDC, amountIn: 0, patchOffset: 0, callData: exactInputCalldata }]);
const v4UstRoute = batchOf([
  { kind: "v4Swap", poolManager: POOL_MGR, currency0: WORMHOLE_UST, currency1: USDC, fee: 100, tickSpacing: 1, zeroForOne: true, amountSpecified: "-1000000" },
  { kind: "v4Sync", poolManager: POOL_MGR, currency: WORMHOLE_UST },
]);
const curveNoOutRoute = flashOf([{ kind: "curveExchange", pool: CURVE, i: 0, j: 1, tokenIn: USDC }]);
const psmBuyNoGemRoute = batchOf([{ kind: "psmBuyGem", psm: PSM, inToken: USDC, usr: "$EXECUTOR", amountIn: "1000000", gemAmt: "1000000" }]);
const redeemNoAssetRoute = batchOf([{ kind: "erc4626Redeem", vault: SUSDS, receiver: "$EXECUTOR", owner: "$EXECUTOR", amountIn: "1000" }]);
const uniRoundTrip = (mid, chainId = 1) => flashOf([
  { kind: "uniV3ExactInputSingle", router: ROUTER, tokenIn: USDC, tokenOut: mid, fee: 100, recipient: "$EXECUTOR" },
  { kind: "uniV3ExactInputSingle", router: ROUTER, tokenIn: mid, tokenOut: USDC, fee: 100, recipient: "$EXECUTOR" },
], { chainId });

// ---------------------------------------------------------------------------------------------------------------
// Rule 2: only step kinds whose every token operand is named
// ---------------------------------------------------------------------------------------------------------------
describe("rule 2: a live depeg route may only use step kinds whose every token operand the builder names", () => {
  it("the allowed kinds are exactly the seven structured kinds, each with its [in, out] token operands", () => {
    assert.deepEqual({ ...P.DEPEG_STEP_TOKEN_OPERANDS }, {
      uniV3ExactInputSingle: ["tokenIn", "tokenOut"],
      curveExchange: ["tokenIn", "tokenOut"],
      psmSellGem: ["gem", "outToken"],
      psmBuyGem: ["inToken", "gem"],
      fluidSwapIn: ["tokenIn", "tokenOut"],
      erc4626Deposit: ["asset", "vault"],
      erc4626Redeem: ["vault", "asset"],
    });
    assert.deepEqual([...P.DEPEG_ALLOWED_STEP_KINDS].sort(), Object.keys(P.DEPEG_STEP_TOKEN_OPERANDS).sort());
    assert.ok(Object.isFrozen(P.DEPEG_STEP_TOKEN_OPERANDS));
    // every encoder kind is either on the list or refused: a kind added to the encoder later is refused until listed
    const refused = Object.keys(E.STEP_BUILDERS).filter((k) => !P.DEPEG_ALLOWED_STEP_KINDS.includes(k)).sort();
    assert.deepEqual(refused, ["raw", "v4Settle", "v4Swap", "v4Sync", "v4Take"]);
    for (const kind of P.DEPEG_ALLOWED_STEP_KINDS) assert.equal(typeof E.STEP_BUILDERS[kind], "function", kind);
  });

  it("P0-1, the reviewer's case: a raw UniV3 exactInput USDC -> Wormhole UST -> USDC builds nothing under a USDC-only allowlist (was: built, bindable)", () => {
    assert.ok(exactInputCalldata.includes(UST.slice(2)), "the forbidden token is only inside the calldata");
    for (const tokenAllowlist of [allowMap({ 1: [USDC] }), allowMap({ 1: STABLES }), null]) {
      assert.match(refusal(rawUstRoute, { tokenAllowlist }), /^STEP_KIND_NOT_ALLOWED: .*step 0: kind "raw" is not allowed in a live depeg route/);
      assert.equal(bindable(rawUstRoute, { tokenAllowlist }), false);
    }
    assert.throws(() => P.depegRouteTokenAddresses(rawUstRoute, { executor: EXECUTOR }), { code: "STEP_KIND_NOT_ALLOWED" });
    // a raw step is refused whatever it carries, also after a structured step
    const benign = flashOf([
      { kind: "uniV3ExactInputSingle", router: ROUTER, tokenIn: USDC, tokenOut: USDS, fee: 100, recipient: "$EXECUTOR" },
      { kind: "raw", target: ROUTER, tokenIn: USDS, tokenOut: USDC, callData: "0x12345678" },
    ]);
    assert.match(refusal(benign), /^STEP_KIND_NOT_ALLOWED: .*step 1: kind "raw"/);
  });

  it("P0-1 armed end to end: the raw route is never planned, signed or sent under a USDC-only allowlist (was: broadcast 1, 4 relay sends)", async () => {
    assertNeverSent(await runArmed(rawUstRoute, { allowlist: { 1: [USDC] } }), /^STEP_KIND_NOT_ALLOWED/, "raw");
  });

  it("P0-2, the reviewer's case: v4Swap + v4Sync on Wormhole UST build nothing (was: built, tokens read as the zero address)", () => {
    for (const tokenAllowlist of [allowMap({ 1: [USDC] }), null]) {
      assert.match(refusal(v4UstRoute, { tokenAllowlist }), /^STEP_KIND_NOT_ALLOWED: .*step 0: kind "v4Swap"/);
      assert.equal(bindable(v4UstRoute, { tokenAllowlist }), false);
    }
    const one = (step) => refusal(batchOf([step]));
    assert.match(one({ kind: "v4Sync", poolManager: POOL_MGR, currency: USDC }), /kind "v4Sync"/, "refused even with an allowlisted currency");
    assert.match(one({ kind: "v4Take", poolManager: POOL_MGR, currency: USDC, to: "$EXECUTOR", amount: "1" }), /kind "v4Take"/);
    assert.match(one({ kind: "v4Settle", poolManager: POOL_MGR, currency: USDC }), /kind "v4Settle"/);
    assert.match(one({ kind: "v4Swap", poolManager: POOL_MGR, currency0: USDC, currency1: USDS, fee: 100, tickSpacing: 1, zeroForOne: true, amountSpecified: "-1" }), /kind "v4Swap"/);
  });

  it("P0-2 armed end to end: the v4Swap / v4Sync route is never planned, signed or sent (was: broadcast 1)", async () => {
    assertNeverSent(await runArmed(v4UstRoute, { allowlist: { 1: [USDC] } }), /^STEP_KIND_NOT_ALLOWED/, "v4");
  });

  it("an unknown, inherited or malformed step kind is refused before the encoder sees it", () => {
    for (const kind of ["", "RAW", "Raw", "curveexchange", "constructor", "__proto__", "toString", "hasOwnProperty", undefined, null, 7, ["raw"], { kind: "curveExchange" }]) {
      const reason = refusal(batchOf([{ kind, pool: CURVE, i: 0, j: 1, tokenIn: USDC, tokenOut: USDS, amountIn: "1" }]));
      assert.match(reason, /^STEP_KIND_NOT_ALLOWED/, String(kind));
    }
    for (const steps of [undefined, null, [], "steps", {}]) assert.match(refusal(batchOf(steps)), /^ROUTE_INVALID/, String(steps));
    assert.match(refusal(batchOf([null])), /^STEP_KIND_NOT_ALLOWED/);
  });

  it("only BATCH_STEPS / FLASH_STEPS routes are read: another V3 path has no token answer here", () => {
    for (const path of ["UNIV4_UNLOCK", "MORPHO_PRELIQ", "", undefined]) {
      assert.throws(() => P.depegRouteTokenAddresses({ ...batchOf([{ kind: "curveExchange", pool: CURVE, i: 0, j: 1, tokenIn: USDC, tokenOut: USDS, amountIn: "1" }]), path }, { executor: EXECUTOR }), { code: "ROUTE_INVALID" }, String(path));
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Rule 3: no silent skips
// ---------------------------------------------------------------------------------------------------------------
/** One healthy route per allowed step kind (the kind under test is `steps[at]`). */
const KIND_ROUTES = {
  uniV3ExactInputSingle: { at: 0, make: (s) => flashOf([s, { kind: "curveExchange", pool: CURVE, i: 1, j: 0, tokenIn: USDS, tokenOut: USDC }]), step: { kind: "uniV3ExactInputSingle", router: ROUTER, tokenIn: USDC, tokenOut: USDS, fee: 100, recipient: "$EXECUTOR" } },
  curveExchange: { at: 1, make: (s) => flashOf([{ kind: "uniV3ExactInputSingle", router: ROUTER, tokenIn: USDC, tokenOut: USDS, fee: 100, recipient: "$EXECUTOR" }, s]), step: { kind: "curveExchange", pool: CURVE, i: 1, j: 0, tokenIn: USDS, tokenOut: USDC } },
  psmSellGem: { at: 0, make: (s) => batchOf([s, { kind: "fluidSwapIn", dex: FLUID, swap0to1: true, tokenIn: USDS, tokenOut: USDC, to: "$EXECUTOR" }]), step: { kind: "psmSellGem", psm: PSM, gem: USDC, outToken: USDS, usr: "$EXECUTOR", amountIn: "100000000000" } },
  fluidSwapIn: { at: 1, make: (s) => batchOf([{ kind: "psmSellGem", psm: PSM, gem: USDC, outToken: USDS, usr: "$EXECUTOR", amountIn: "100000000000" }, s]), step: { kind: "fluidSwapIn", dex: FLUID, swap0to1: true, tokenIn: USDS, tokenOut: USDC, to: "$EXECUTOR" } },
  psmBuyGem: { at: 1, make: (s) => flashOf([{ kind: "uniV3ExactInputSingle", router: ROUTER, tokenIn: USDC, tokenOut: USDS, fee: 100, recipient: "$EXECUTOR" }, s]), step: { kind: "psmBuyGem", psm: PSM, inToken: USDS, gem: USDC, usr: "$EXECUTOR", amountIn: "1000000000000000000000", gemAmt: "1000000000" } },
  erc4626Deposit: { at: 0, make: (s) => flashOf([s, { kind: "erc4626Redeem", vault: SUSDS, asset: USDS, receiver: "$EXECUTOR", owner: "$EXECUTOR" }, { kind: "curveExchange", pool: CURVE, i: 1, j: 0, tokenIn: USDS, tokenOut: USDC }], { loanToken: USDS }), step: { kind: "erc4626Deposit", vault: SUSDS, asset: USDS, receiver: "$EXECUTOR" } },
  erc4626Redeem: { at: 1, make: (s) => flashOf([{ kind: "erc4626Deposit", vault: SUSDS, asset: USDS, receiver: "$EXECUTOR" }, s, { kind: "curveExchange", pool: CURVE, i: 1, j: 0, tokenIn: USDS, tokenOut: USDC }], { loanToken: USDS }), step: { kind: "erc4626Redeem", vault: SUSDS, asset: USDS, receiver: "$EXECUTOR", owner: "$EXECUTOR" } },
};
const onChain = (route, chainId) => ({ ...route, chainId });

describe("rule 3: a token operand that is missing, zero or not an address refuses the route (never skipped)", () => {
  it("P1-1, the reviewer's cases: curveExchange without tokenOut, psmBuyGem without gem, erc4626Redeem without asset build nothing (were: built)", () => {
    assert.match(refusal(curveNoOutRoute, { tokenAllowlist: allowMap({ 1: [USDC] }) }), /^ROUTE_TOKEN_MISSING: .*step 0 \(curveExchange\) tokenOut is missing$/);
    assert.match(refusal(psmBuyNoGemRoute, { tokenAllowlist: allowMap({ 1: [USDC] }) }), /^ROUTE_TOKEN_MISSING: .*step 0 \(psmBuyGem\) gem is missing$/);
    assert.match(refusal(redeemNoAssetRoute, { tokenAllowlist: allowMap({ 1: [USDC, SUSDS] }) }), /^ROUTE_TOKEN_MISSING: .*step 0 \(erc4626Redeem\) asset is missing$/);
    for (const r of [curveNoOutRoute, psmBuyNoGemRoute, redeemNoAssetRoute]) assert.equal(bindable(r), false);
    // the encoder alone still accepts them (it substitutes the zero address): the refusal is this bot's
    assert.equal(E.buildStepsFromTemplate(curveNoOutRoute.steps, { executor: EXECUTOR })[0].tokenOut, ZERO);
  });

  it("P1-1 armed end to end: none of the three omitted-token routes is planned, signed or sent", async () => {
    for (const [label, route] of [["curveExchange tokenOut", curveNoOutRoute], ["psmBuyGem gem", psmBuyNoGemRoute], ["erc4626Redeem asset", redeemNoAssetRoute]]) {
      assertNeverSent(await runArmed(route, { allowlist: { 1: STABLES } }), /^ROUTE_TOKEN_MISSING/, label);
    }
  });

  it("every token operand of every allowed kind: omitted, null, empty, zero, not an address, forbidden, not allowlisted", () => {
    let checked = 0;
    for (const [kind, { at, make, step }] of Object.entries(KIND_ROUTES)) {
      assert.equal(buildOne(make(step)).plans.length, 1, `${kind}: control, the healthy route binds`);
      for (const field of P.DEPEG_STEP_TOKEN_OPERANDS[kind]) {
        const label = `${kind}.${field}`;
        const without = { ...step };
        delete without[field];
        assert.match(refusal(make(without)), new RegExp(`^ROUTE_TOKEN_MISSING: .*step ${at} \\(${kind}\\) ${field} is missing$`), label);
        for (const empty of [null, ""]) assert.match(refusal(make({ ...step, [field]: empty })), /^ROUTE_TOKEN_MISSING/, `${label} ${JSON.stringify(empty)}`);
        assert.match(refusal(make({ ...step, [field]: ZERO })), new RegExp(`^ROUTE_TOKEN_MISSING: .*${field} is the zero address$`), label);
        for (const junk of ["USDC", "$EXECUTOR", `${USDC}00`, USDC.slice(2), 5, true, [USDC], { address: USDC }]) {
          assert.match(refusal(make({ ...step, [field]: junk })), /^ROUTE_INVALID: .*is not an address$/, `${label} ${JSON.stringify(junk)}`);
        }
        assert.match(refusal(make({ ...step, [field]: WORMHOLE_UST })), /^FORBIDDEN_TOKEN_ADDRESS/, label);
        assert.match(refusal(make({ ...step, [field]: OTHER })), new RegExp(`^TOKEN_NOT_ALLOWLISTED: .*${OTHER} is not on the chain 1 token allowlist$`), label);
        checked += 1;
      }
    }
    assert.equal(checked, 14, "7 kinds x 2 token operands");
  });

  it("route-level tokens: a missing / zero / malformed profitToken or flash.loanToken refuses the route", () => {
    const base = KIND_ROUTES.uniV3ExactInputSingle.make(KIND_ROUTES.uniV3ExactInputSingle.step);
    for (const bad of [undefined, null, "", ZERO]) {
      assert.match(refusal({ ...base, profitToken: bad }), /^ROUTE_TOKEN_MISSING: .*profitToken/, String(bad));
      assert.match(refusal({ ...base, flash: { ...base.flash, loanToken: bad } }), /^ROUTE_TOKEN_MISSING: .*flash\.loanToken/, String(bad));
    }
    assert.match(refusal({ ...base, flash: undefined }), /^ROUTE_TOKEN_MISSING: .*flash\.loanToken is missing/);
    assert.match(refusal({ ...base, profitToken: "USDC" }), /^ROUTE_INVALID/);
    assert.match(refusal({ ...base, profitToken: OTHER }), /^TOKEN_NOT_ALLOWLISTED/);
    assert.match(refusal({ ...base, flash: { ...base.flash, loanToken: WORMHOLE_UST } }), /^FORBIDDEN_TOKEN_ADDRESS/);
  });

  it("the token set is complete: it equals the template operands, and the built steps approve / measure nothing else", () => {
    for (const [kind, { make, step }] of Object.entries(KIND_ROUTES)) {
      const route = make(step);
      const tokens = P.depegRouteTokenAddresses(route, { executor: EXECUTOR });
      const built = E.buildStepsFromTemplate(route.steps, { executor: EXECUTOR });
      for (const s of built) {
        assert.ok(tokens.has(s.tokenIn) && tokens.has(s.tokenOut), kind);
        assert.notEqual(s.tokenIn, ZERO, kind);
        assert.notEqual(s.tokenOut, ZERO, kind);
      }
      assert.ok(tokens.has(route.profitToken) && tokens.has(route.flash?.loanToken ?? route.profitToken), kind);
    }
    // an operand the encoder would not see (inherited, so Object.entries drops it) is not accepted as declared
    const inherited = Object.assign(Object.create({ tokenOut: USDS }), { kind: "curveExchange", pool: CURVE, i: 0, j: 1, tokenIn: USDC });
    assert.throws(() => P.depegRouteTokenAddresses(flashOf([inherited]), { executor: EXECUTOR }), { code: "ROUTE_TOKEN_MISSING" });
    const hidden = { kind: "curveExchange", pool: CURVE, i: 0, j: 1, tokenIn: USDC };
    Object.defineProperty(hidden, "tokenOut", { value: USDS, enumerable: false });
    assert.throws(() => P.depegRouteTokenAddresses(flashOf([hidden]), { executor: EXECUTOR }), { code: "ROUTE_INVALID", message: /built tokens differ/ });
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Rule 1: the allowlist is required to arm
// ---------------------------------------------------------------------------------------------------------------
describe("rule 1: STABLE_DEPEG_TOKEN_ALLOWLIST_JSON is required to arm; nothing binds without it", () => {
  const healthy = (chainId) => uniRoundTrip(USDS, chainId);

  it("the builder: no allowlist binds nothing (was: only the forbidden-address set applied)", () => {
    for (const chainId of [1, 8453, 999, 196, 9745, 43114]) {
      const route = healthy(chainId);
      assert.match(refusal(route, { chainId, tokenAllowlist: null }), new RegExp(`^TOKEN_ALLOWLIST_REQUIRED: .*set STABLE_DEPEG_TOKEN_ALLOWLIST_JSON for chain ${chainId}$`), String(chainId));
      const noArg = P.buildDepegLivePlans({
        plans: [{ opportunityId: "opp-1", chainId, optimalFlashUsdMicro: 1_000_000n }], acceptedIds: new Set(["opp-1"]), routes: new Map([["opp-1", route]]),
        executorByChain: new Map([[chainId, EXECUTOR]]), nativeUsdMicro: 3000n * 1_000_000n,
      });
      assert.deepEqual([noArg.plans.length, noArg.skipped[0].reason.split(":")[0]], [0, "TOKEN_ALLOWLIST_REQUIRED"], `${chainId}: the argument left out`);
      assert.equal(bindable(route, { chainId, tokenAllowlist: null }), false, String(chainId));
      assert.match(refusal(route, { chainId, tokenAllowlist: allowMap({ 5: STABLES }) }), /^TOKEN_NOT_ALLOWLISTED/, "another chain's list allows nothing here");
      assert.match(refusal(route, { chainId, tokenAllowlist: new Map([[chainId, new Set()]]) }), /^TOKEN_NOT_ALLOWLISTED/, "an empty list allows nothing");
      assert.match(refusal(route, { chainId, tokenAllowlist: { [chainId]: STABLES } }), /^TOKEN_NOT_ALLOWLISTED/, "a plain object is not an allowlist");
      assert.equal(buildOne(route, { chainId }).plans.length, 1, `chain ${chainId}: control, the listed route binds`);
    }
    assert.throws(() => P.assertDepegRouteTokens(healthy(1), { executor: EXECUTOR }), { code: "TOKEN_ALLOWLIST_REQUIRED" });
    // the forbidden-address layer still answers first, with or without an allowlist
    assert.match(refusal(uniRoundTrip(UST), { tokenAllowlist: null }), /^FORBIDDEN_TOKEN_ADDRESS/);
  });

  it("hasDepegTokenAllowlistFor: only a non-empty Set under the chain's own key counts", () => {
    const m = allowMap({ 1: [USDC], 8453: [] });
    assert.equal(P.hasDepegTokenAllowlistFor(m, 1), true);
    assert.equal(P.hasDepegTokenAllowlistFor(m, 8453), false, "an empty list");
    assert.equal(P.hasDepegTokenAllowlistFor(m, 999), false, "an unnamed chain");
    for (const bad of [null, undefined, {}, { 1: [USDC] }, "1", new Map([[1, [USDC]]]), new Map([["1", new Set([USDC])]])]) assert.equal(P.hasDepegTokenAllowlistFor(bad, 1), false);
  });

  it("P1-2 armed start: no allowlist, another chain's allowlist or an empty list is BAD_CONFIG on Ethereum and on Base, before any key or RPC use", async () => {
    for (const chainId of [1, 8453]) {
      for (const [label, allowlist] of [["unset", undefined], ["blank", "  "], ["another chain only", { [chainId === 1 ? 8453 : 1]: STABLES }], ["empty list", { [chainId]: [] }], ["empty object", {}]]) {
        const r = await runArmed(healthy(chainId), { chainId, allowlist });
        assert.equal(r.refusedStart?.code, "BAD_CONFIG", `${chainId} ${label}`);
        assert.match(r.refusedStart.message, new RegExp(`chain ${chainId}: STABLE_DEPEG_TOKEN_ALLOWLIST_JSON has no token allowlist for this chain; it is required to arm`), `${chainId} ${label}`);
        assert.equal(r.sent, 0, `${chainId} ${label}`);
        assert.equal(r.signerReads, 0, `${chainId} ${label}: refused before the signer session opened`);
      }
      const bad = await runArmed(healthy(chainId), { chainId, allowlist: "{oops" });
      assert.equal(bad.refusedStart?.code, "TOKEN_ALLOWLIST_INVALID");
      const forbiddenListed = await runArmed(healthy(1), { chainId: 1, allowlist: { 1: [USDC, UST] } });
      assert.equal(forbiddenListed.refusedStart?.code, "TOKEN_ALLOWLIST_INVALID", "a forbidden address cannot be allowlisted");
    }
  });

  it("P1-2, the reviewer's case: Wormhole UST's address labelled USD1 on Base, allowlist unset, is never broadcast (was: broadcast 1)", async () => {
    assert.equal(Object.hasOwn(FORBIDDEN_TOKEN_ADDRESSES_BY_CHAIN, 8453), false, "Base has no forbidden-address entries: the symbol was its only layer");
    const gate = evaluateAtomicDepegRouteGate({ asset: "USD1", legs: ["USD1", "USDC"], regime: "DEPEG_PANIC_ALERT", depegBp: 900n, netProfitUsdMicro: 5_000_000n, netMarginBps: 10n, env: DISARMED });
    assert.equal(gate.accepted, true, "the symbol is free text");
    const route = uniRoundTrip(UST, 8453);
    const unset = await runArmed(route, { chainId: 8453 });
    assert.equal(unset.refusedStart?.code, "BAD_CONFIG");
    assert.equal(unset.sent, 0);
    assertNeverSent(await runArmed(route, { chainId: 8453, allowlist: { 8453: [USDC, USDS] } }), /^TOKEN_NOT_ALLOWLISTED: .*0xa693b19d2931d498c5b318df961919bb4aee87a5 is not on the chain 8453 token allowlist$/, "set");
  });

  it("main(): an armed start without the allowlist exits 2 (LIVE_ARMED_REFUSED: BAD_CONFIG) and sends nothing", async () => {
    for (const chainId of [1, 8453]) {
      const dir = tempDir();
      const mock = createMockEvm({ chainId, executor: EXECUTOR, l1FeeUpperBoundWei: 1_000n, onCall: executorCalls({ actual: 50_000_000n }) });
      try {
        const env = { ...armedEnvFor({ dir, chainId, route: healthy(chainId) }), ...twoScanHosts(chainId), STABLE_DEPEG_STATE_DIR: path.join(dir, "s") };
        let text = "";
        const code = await main(["--once"], { env, loadDotenv: false, stdout: { write: (s) => { text += s; } }, live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] }, now: () => NOW });
        assert.equal(code, 2, text);
        assert.match(text, /LIVE_ARMED_REFUSED: live preflight failed \(BAD_CONFIG: .*STABLE_DEPEG_TOKEN_ALLOWLIST_JSON has no token allowlist for this chain/);
        assert.equal(mock.state.relayLog.length + mock.state.sequencerLog.length, 0);
      } finally {
        fs.rmSync(dir, { recursive: true, force: true });
      }
    }
  });

  it("disarmed scanning is unaffected: main(--sample) with no allowlist still exits 0", async () => {
    const dir = tempDir();
    try {
      let text = "";
      const code = await main(["--sample", "--state-dir", dir], {
        env: { STABLE_DEPEG_LIVE_ARMED: "0" }, loadDotenv: false, stdout: { write: (s) => { text += s; } }, now: () => NOW,
        fetchImpl: async () => { throw new Error("sample mode must never touch network"); },
      });
      assert.equal(code, 0, text);
      assert.match(text, /DRY RUN ONLY/);
      assert.equal(P.loadDepegTokenAllowlist({}), null);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------
// A fix that refuses everything is a defect: every allowed kind still reaches the signer and broadcasts
// ---------------------------------------------------------------------------------------------------------------
describe("positive controls: with a correct allowlist a healthy USDS / USDC plan is signed and broadcast on Ethereum and on Base", () => {
  for (const [chainName, chainId] of [["Ethereum", 1], ["Base", 8453]]) {
    it(`${chainName} (${chainId}): one armed broadcast per allowed step kind (all 7), under an allowlist that names exactly the route's tokens`, async () => {
      for (const [kind, { make, step }] of Object.entries(KIND_ROUTES)) {
        const route = onChain(make(step), chainId);
        const tokens = [...P.depegRouteTokenAddresses(route, { executor: EXECUTOR })];
        assert.ok(route.steps.some((s) => s.kind === kind));
        const ok = await runArmed(route, { chainId, allowlist: { [chainId]: tokens } });
        assert.equal(ok.refusedStart, undefined, kind);
        assert.equal(ok.atomic, true, kind);
        assert.equal(ok.out.planned, 1, `${kind}: ${JSON.stringify(ok.out.planSkips)}`);
        assert.equal(ok.out.broadcast, 1, `${kind}: ${JSON.stringify(ok.out.results, big)}`);
        assert.equal(ok.out.results[0].outcome, "BROADCAST", kind);
        assert.ok(ok.sent >= 1, kind);
        // the same route with one of its tokens left off the list is not sent
        const short = await runArmed(route, { chainId, allowlist: { [chainId]: tokens.slice(1) } });
        assert.equal(short.sent, 0, kind);
        assert.match(short.out.planSkips.at(-1).reason, /^TOKEN_NOT_ALLOWLISTED/, kind);
      }
    });
  }

  it("the route kinds cover the whole allowed list", () => {
    assert.deepEqual(Object.keys(KIND_ROUTES).sort(), [...P.DEPEG_ALLOWED_STEP_KINDS].sort());
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Minor: route.chainId is validated strictly
// ---------------------------------------------------------------------------------------------------------------
describe("route.chainId: a positive safe integer or its canonical decimal string, nothing that merely coerces to one", () => {
  it("true, \"0x1\", \" 1 \", 1n, 1.5, [1], \"01\", 0, -1, null are refused even with a healthy token (were: coerced to 1 and built)", () => {
    for (const cid of [true, "0x1", " 1 ", "1 ", 1n, 1.5, [1], "01", "1e0", "+1", 0, -1, null, undefined, NaN, Infinity, {}, "1.0", "١"]) {
      const route = { ...uniRoundTrip(USDS), chainId: cid };
      assert.throws(() => P.depegRouteChainId(route), { code: "ROUTE_INVALID" }, String(cid));
      assert.match(refusal(route), /^ROUTE_INVALID: .*route\.chainId must be a positive integer or its decimal string$/, String(cid));
      assert.equal(bindable(route), false, String(cid));
      assert.throws(() => P.assertDepegRouteTokens(route, { executor: EXECUTOR, tokenAllowlist: allowMap({ 1: STABLES }) }), { code: "ROUTE_INVALID" }, String(cid));
    }
  });

  it("1 and \"1\" bind; a forbidden token is still refused under either spelling", () => {
    for (const cid of [1, "1"]) {
      assert.equal(P.depegRouteChainId({ chainId: cid }), 1);
      assert.equal(buildOne(uniRoundTrip(USDS, cid)).plans.length, 1, JSON.stringify(cid));
      assert.match(refusal(uniRoundTrip(UST, cid)), /^FORBIDDEN_TOKEN_ADDRESS/, JSON.stringify(cid));
    }
    assert.equal(P.depegRouteChainId({ chainId: "8453" }), 8453);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P2-1: stacked wrapper tags (third layer)
// ---------------------------------------------------------------------------------------------------------------
const STACKED = [
  "wsUST", "axlwUST", "USTv2po", "waUST", "wstUST", "awUST", "swUST", "USTpov2", "wUSTwhv2", "wstAMPL", "wsUSDN", "TERRAUST", "PORTALUST",
  "SHUTTLEUST", "USTclassic",
];
const STACKED_EXTRA = ["bUST", "pUST", "axlwUSTCv2po", "wwwUST", "USTv2v3", "wormholeaxlUST", "wsUSTwh", "stakedwrappedUSTC", "USTwormholev2", "wsaIRON", "cwTITAN"];
const LEGIT = [
  "USTB", "sUSDe", "USDe", "USDT", "USDT0", "USDT.e", "BUSD", "AUSD", "FRAXUSD", "USDS", "USDS.e", "crvUSD", "USDC", "USDC.e", "USDbC", "DAI",
  "GHO", "BOLD", "feUSD", "USDH", "USD0", "PYUSD", "RLUSD", "TUSD", "GUSD", "LUSD", "sUSD", "eUSD", "mkUSD", "DOLA", "MIM", "FRAX", "frxUSD",
  "USDM", "USDY", "OUSG", "BUIDL", "USD1", "USX", "FDUSD", "TRUST",
  "crvUSD.e", "DAI.e", "USD0++", "s-USTB", "sDAI", "sUSDS", "wstUSR", "USDtb", "USTBL", "USDa", "WETH", "aUSDC", "sFRAX", "scrvUSD", "USR", "USDP",
  "wstETH", "WBTC", "cbBTC", "stETH", "weETH", "rETH", "USDf", "sUSDf", "deUSD", "USDL", "rUSD", "wM", "USDX", "syrupUSDC", "USDG", "stUSDS",
  "wsUSDS", "wstUSDT", "awUSDC", "USDCv2", "aEthUSDC", "waBasUSDC", "csUSDL", "PT-sUSDe", "bUSDC", "pUSDC", "bUSD", "USDB", "sUSDB", "USTBv2",
];

describe("P2-1 symbols: two or more stacked wrapper / bridge / version tags around a forbidden name are refused", () => {
  it("the reviewer's 15 stacked spellings are refused by matcher and atomic gate (were: all accepted)", () => {
    assert.equal(STACKED.length, 15);
    for (const s of [...STACKED, ...STACKED_EXTRA]) {
      assert.equal(isForbiddenAlgoSymbol(s), true, s);
      const g = evaluateAtomicDepegRouteGate({ asset: s, legs: [s, "USDC"], regime: "DEPEG_PANIC_ALERT", depegBp: 900n, netProfitUsdMicro: 5_000_000n, netMarginBps: 10n, env: DISARMED });
      assert.equal(g.accepted, false, s);
      assert.ok(g.reasons.includes("ALGORITHMIC_OR_UNBACKED_STABLECOIN_HARD_REFUSED"), s);
    }
  });

  it("over-blocking: the legitimate tickers of the earlier rounds (and more) still pass; USDN / USN stay refused by symbol", () => {
    assert.deepEqual(LEGIT.filter((s) => isForbiddenAlgoSymbol(s)), []);
    for (const s of ["USDN", "USN", "wsUSDN", "sUSN"]) assert.equal(isForbiddenAlgoSymbol(s), true, s);
  });

  it("a long tag run is decided in linear time and a near miss is not a match", () => {
    assert.equal(isForbiddenAlgoSymbol(`${"w".repeat(4000)}UST`), true);
    assert.equal(isForbiddenAlgoSymbol(`${"w".repeat(4000)}USTB`), false);
    assert.equal(isForbiddenAlgoSymbol(`${"ws".repeat(2000)}xUST`), false, "x is not a tag");
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P2-2: the configured CLMM fee stand-in is parsed strictly
// ---------------------------------------------------------------------------------------------------------------
describe("P2-2: fetchClmmPoolOnChain never turns an empty or negative configured feePips into a fee", () => {
  const rpc = ({ feeOk }) => ({
    async call(method, params) {
      const [rows] = abiDecode([{ array: { tuple: ["address", "bool", "bytes"] } }], `0x${params[0].data.slice(10)}`);
      return abiEncode([{ array: { tuple: ["bool", "bytes"] } }], [rows.map(([t, , d]) => {
        const s = d.slice(0, 10);
        if (t === CLMM && s === FN_SLOT0.selector) return [true, abiEncode(["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"], [isqrt((10n ** 12n * 10_000n << 192n) / 9_962n), 0n, 0n, 0n, 0n, 0n, true])];
        if (t === CLMM && s === FN_LIQUIDITY.selector) return [true, abiEncode(["uint128"], [120_000_000n * 10n ** 12n])];
        if (t === CLMM && s === selector("fee()") && feeOk) return [true, abiEncode(["uint24"], [500n])];
        if (t === CURVE && s === FN_CURVE_A_PRECISE.selector) return [true, abiEncode(["uint256"], [200_000n])];
        if (t === CURVE && s === FN_CURVE_FEE.selector) return [true, abiEncode(["uint256"], [1_000_000n])];
        if (t === CURVE && s === FN_CURVE_GET_BALANCES.selector) return [true, abiEncode(["uint256[]"], [[50_000_000n * 10n ** 6n, 50_000_000n * 10n ** 6n]])];
        if (t === CURVE && s === FN_CURVE_STORED_RATES.selector) return [true, abiEncode(["uint256[]"], [[10n ** 30n, 10n ** 30n]])];
        return [false, "0x"];
      })]);
    },
  });
  const pool = (feePips) => ({ poolAddress: CLMM, decimals0: 6, decimals1: 18, feePips });

  it("the reviewer's cases: \"\", \"   \" and -100 refuse the pool when fee() reverts (were: 0n, 0n and -100n)", async () => {
    for (const bad of ["", "   ", -100, "-100", "-1", 1_000_000, "1000000", 1.5, "1.5", "abc", "0x64", "1e2", NaN, Infinity, true, false, [], {}, [100], -0.5]) {
      await assert.rejects(fetchClmmPoolOnChain(rpc({ feeOk: false }), pool(bad)), { code: "INVALID_INPUT" }, JSON.stringify(bad));
    }
    for (const unset of [undefined, null]) await assert.rejects(fetchClmmPoolOnChain(rpc({ feeOk: false }), pool(unset)), { code: "RPC_POOL_READ_FAILED" });
  });

  it("a well-formed configured fee still stands in, and a readable fee() still wins", async () => {
    for (const [cfg, want] of [[3000, 3000n], ["3000", 3000n], [100n, 100n], [0, 0n], ["0", 0n], [999_999, 999_999n]]) {
      assert.equal((await fetchClmmPoolOnChain(rpc({ feeOk: false }), pool(cfg))).feePips, want, String(cfg));
    }
    assert.equal((await fetchClmmPoolOnChain(rpc({ feeOk: true }), pool(3000))).feePips, 500n);
    assert.equal((await fetchClmmPoolOnChain(rpc({ feeOk: true }), pool(undefined))).feePips, 500n);
  });

  it("the Curve refusal tells the operator how a pre-NG pool is configured (offpegFeeMultiplier: 0)", async () => {
    assert.ok(FN_CURVE_OFFPEG_FEE_MULT.selector);
    await assert.rejects(fetchCurvePoolOnChain(rpc({ feeOk: true }), { poolAddress: CURVE }), (e) => e.code === "RPC_POOL_READ_FAILED" && /pre-NG pool without the method sets offpegFeeMultiplier: 0/.test(e.message));
    assert.equal((await fetchCurvePoolOnChain(rpc({ feeOk: true }), { poolAddress: CURVE, offpegFeeMultiplier: 0 })).offpegFeeMultiplier, 0n);
  });
});

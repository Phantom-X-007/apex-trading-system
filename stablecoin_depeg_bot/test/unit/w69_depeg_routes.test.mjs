/**
 * W69 depeg routes + token allowlist (owner-approved): the committed STABLE_DEPEG_EXECUTION_ROUTES_FILE /
 * STABLE_DEPEG_TOKEN_ALLOWLIST_FILE, the strict file loader (resolveDepegTargetFiles), direction-keyed route binding
 * (resolveDepegRoute) and the exact calldata each route binds to. Offline: the recorded fixture is the provenance file's
 * `facts` (pool fee tiers, LitePSM tout / to18ConversionFactor, lender balances at the pinned block). No keys, no I/O.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, it } from "node:test";
import { fileURLToPath } from "node:url";

import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { functionSelector } from "../../../keepers_evm/evm_live_signer.mjs";
import {
  buildDepegLivePlans, depegRouteForPlan, depegRoutePredicate, isBindableAtomicDepegRoute, isDryRunAtomicDepegRoute, loadDepegRoutes,
  loadDepegTokenAllowlist, resolveDepegRoute, resolveDepegTargetFiles, selectDepegCycleRoutes, DEPEG_TARGET_FILE_MAX_BYTES,
} from "../../depeg_live_plans.mjs";
import { createDepegProductionSizing } from "../../depeg_lender_liquidity.mjs";
import { main } from "../../depeg_runner.mjs";
import { buildDepegRoutes, routesAllowlist } from "../../targets/generate_depeg_routes.mjs";

const BOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const ROOT = path.resolve(BOT, "..");
const T = (f) => path.join(BOT, "targets", f);
const readJson = (f) => JSON.parse(fs.readFileSync(T(f), "utf8"));
const ROUTES = readJson("depeg_routes.json");
const ALLOW = readJson("token_allowlist.json");
const PROPOSED = readJson("token_allowlist.proposed.json");
const POOLS = readJson("depeg_pools.json");
const BOOK = readJson("owner_book.tokens.json");
const PROV = readJson("depeg_routes.provenance.json");
const EXECUTOR = "0x0000000000000000000000000000000000000ec3";
const EXEC = new Map([[1, EXECUTOR], [42161, EXECUTOR]]);
const NATIVE_USD = 3_000_000_000n;
const ROUTES_TEXT = JSON.stringify(ROUTES);
const routes = loadDepegRoutes({ STABLE_DEPEG_EXECUTION_ROUTES_JSON: ROUTES_TEXT });
const allow = loadDepegTokenAllowlist({ STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify(ALLOW) });
const STEP_TUPLE = "(address,address,address,uint8,uint256,uint256,bytes)";
const FLASH_ARGS = ["uint8", "address", "address", "uint256", `${STEP_TUPLE}[]`, "address", "uint256"];
const tokenOf = (chainId, sym) => BOOK.chains[String(chainId)].tokens[sym];

const planFor = (key, extra = {}) => {
  const [opportunityId, direction] = key.split(":");
  return { opportunityId, direction, chainId: ROUTES[key].chainId, chainName: ROUTES[key].chainId === 1 ? "ethereum" : "arbitrum", optimalFlashUsdMicro: 25_000_000_000n, ...extra };
};
const build = (plan, opts = {}) => buildDepegLivePlans({
  plans: [plan], acceptedIds: new Set([plan.opportunityId]), routes, executorByChain: EXEC, nativeUsdMicro: NATIVE_USD, tokenAllowlist: allow, ...opts,
});

/** The V3 call a plan binds to, decoded: flash leg (or the UniV4 unlock) and every Step. */
function decodeBound(data) {
  const sel = data.slice(0, 10);
  if (sel === E.V3_SELECTORS.executeFlashSteps) {
    const [kind, provider, loanToken, amount, steps, profitToken, minProfit] = E.abiDecode(FLASH_ARGS, `0x${data.slice(10)}`);
    return { path: "FLASH_STEPS", kind: Number(kind), provider, loanToken, amount, steps, profitToken, minProfit };
  }
  assert.equal(sel, E.V3_SELECTORS.executeUniV4Unlock);
  const [pm, unlockData, profitToken, minProfit] = E.abiDecode(["address", "bytes", "address", "uint256"], `0x${data.slice(10)}`);
  const [steps] = E.abiDecode([`${STEP_TUPLE}[]`], unlockData);
  return { path: "UNIV4_UNLOCK", provider: pm, steps, profitToken, minProfit };
}
const sel = (cd) => cd.slice(0, 10);
const SEL = Object.fromEntries(Object.entries(E.VENUE_SIGNATURES).map(([k, sig]) => [k, functionSelector(sig)]));

describe("W69 committed routes + allowlist", () => {
  it("env.example points the bot at the committed files and keeps the *_JSON forms blank", () => {
    const env = fs.readFileSync(path.join(BOT, "env.example"), "utf8");
    assert.match(env, /^STABLE_DEPEG_EXECUTION_ROUTES_FILE=stablecoin_depeg_bot\/targets\/depeg_routes\.json$/m);
    assert.match(env, /^STABLE_DEPEG_TOKEN_ALLOWLIST_FILE=stablecoin_depeg_bot\/targets\/token_allowlist\.json$/m);
    assert.match(env, /^STABLE_DEPEG_EXECUTION_ROUTES_JSON=$/m);
    assert.match(env, /^STABLE_DEPEG_TOKEN_ALLOWLIST_JSON=$/m);
    assert.match(env, /^STABLE_DEPEG_LIVE_ARMED=0$/m);
  });

  it("9 routes: every Curve x UniV3 pool in both directions, the LitePSM pool in REDEEM_VIA_PSM only (mint stays off)", () => {
    const want = [];
    for (const s of POOLS) {
      if (s.routeKind === "CURVE_CLMM_ARB") want.push(`${s.opportunityId}:CURVE_TO_CLMM`, `${s.opportunityId}:CLMM_TO_CURVE`);
      else {
        want.push(`${s.opportunityId}:REDEEM_VIA_PSM`);
        assert.equal(s.psm.mintCapRemainingUsdMicro, "0", "the PSM mint cap stays 0 (owner decision)");
      }
    }
    assert.deepEqual(Object.keys(ROUTES).sort(), want.sort());
    assert.equal(routes.size, 9);
    for (const [k, r] of Object.entries(ROUTES)) assert.equal(r.direction, k.split(":")[1], `${k}: declared direction matches its key`);
    assert.ok(!Object.keys(ROUTES).some((k) => k.endsWith(":MINT_VIA_PSM")));
  });

  it("the allowlist is exactly the tokens the routes touch, and every one is on #776's verified proposal", () => {
    assert.deepEqual(ALLOW, routesAllowlist(ROUTES));
    for (const [c, list] of Object.entries(ALLOW)) for (const t of list) assert.ok(PROPOSED[c].includes(t), `${t} on ${c}`);
    assert.deepEqual(Object.fromEntries(Object.entries(ALLOW).map(([c, l]) => [c, l.length])), { 1: 5, 42161: 2 });
  });

  it("the routes rebuild byte-for-byte from the recorded provenance facts (pinned-block fixture)", () => {
    const { routes: rebuilt, omitted } = buildDepegRoutes({ specs: POOLS, book: BOOK, facts: PROV.facts });
    assert.deepEqual(rebuilt, ROUTES);
    assert.deepEqual(omitted.map((o) => `${o.opportunityId}:${o.direction ?? ""}`), ["eth-dai-usdc-mcdlitepsmusdca-univ3-100:MINT_VIA_PSM"]);
    // every address in the routes is a verified pool / token (#776) or a verified venue row of this provenance
    const known = new Set([...readJson("depeg_pools.provenance.json").addresses, ...PROV.addresses].map((a) => `${a.chainId}|${a.address}`));
    for (const r of Object.values(ROUTES)) {
      for (const a of JSON.stringify(r).match(/0x[0-9a-f]{40}/g)) assert.ok(known.has(`${r.chainId}|${a}`), `${a} on ${r.chainId} has a provenance row`);
    }
  });

  it("Curve legs carry the pool's coin indices and token decimals; UniV3 legs the on-chain fee of the scanned pool", () => {
    for (const s of POOLS.filter((p) => p.routeKind === "CURVE_CLMM_ARB")) {
      const a = tokenOf(s.chainId, s.tokenA);
      const b = tokenOf(s.chainId, s.tokenB);
      const fee = PROV.facts.pools[s.opportunityId].clmmFeePips;
      assert.equal(fee, s.opportunityId.endsWith("-500") ? "500" : "100");
      const c2c = ROUTES[`${s.opportunityId}:CURVE_TO_CLMM`];
      assert.deepEqual(c2c.steps.map((x) => [x.kind, x.i, x.j, x.tokenIn, x.tokenOut, x.fee]), [
        ["curveExchange", String(s.curve.idxA), String(s.curve.idxB), a.address, b.address, undefined],
        ["uniV3ExactInputSingle", undefined, undefined, b.address, a.address, fee],
      ]);
      const l2c = ROUTES[`${s.opportunityId}:CLMM_TO_CURVE`];
      assert.deepEqual(l2c.steps.map((x) => [x.kind, x.i, x.j, x.tokenIn, x.tokenOut, x.fee]), [
        ["uniV3ExactInputSingle", undefined, undefined, a.address, b.address, fee],
        ["curveExchange", String(s.curve.idxB), String(s.curve.idxA), b.address, a.address, undefined],
      ]);
      for (const r of [c2c, l2c]) {
        assert.equal(r.flash.loanToken, a.address, "the scanner borrows tokenA");
        assert.equal(r.flash.amount, "FROM_PLAN");
        assert.equal(r.flashUsdMicroToRaw, (10n ** BigInt(a.decimals - 6)).toString());
        assert.deepEqual([r.profitToken, r.profitTokenDecimals, r.profitTokenPriceUsd, r.minProfit], [a.address, a.decimals, "1", (10n ** BigInt(a.decimals)).toString()]);
        assert.equal(r.steps.find((x) => x.kind === "curveExchange").pool, s.curve.poolAddress);
      }
      // tokenA is the CLMM token0 (pools file + on-chain token0()): A->B is zeroForOne, B->A oneForZero
      assert.ok(a.address < b.address);
    }
  });

  it("LitePSM redeem route: fixed DAI borrow, buyGem gemAmt = DAI / to18ConversionFactor at tout 0, then USDC->DAI", () => {
    const r = ROUTES["eth-dai-usdc-mcdlitepsmusdca-univ3-100:REDEEM_VIA_PSM"];
    const f = PROV.facts.pools["eth-dai-usdc-mcdlitepsmusdca-univ3-100"];
    assert.deepEqual([f.psmTin, f.psmTout, f.psmConv], ["0", "0", "1000000000000"]);
    const dai = tokenOf(1, "DAI").address;
    const usdc = tokenOf(1, "USDC").address;
    assert.deepEqual([r.flash.loanToken, r.flash.amount, r.profitToken, r.profitTokenDecimals], [dai, "10000000000000000000000", dai, 18]);
    assert.deepEqual(r.steps[0], { kind: "psmBuyGem", psm: "0xf6e72db5454dd049d0788e411b06cfaf16853042", inToken: dai, gem: usdc, usr: "$EXECUTOR", gemAmt: "10000000000", amountIn: "10000000000000000000000" });
    assert.deepEqual([r.steps[1].kind, r.steps[1].tokenIn, r.steps[1].tokenOut, r.steps[1].fee], ["uniV3ExactInputSingle", usdc, dai, "100"]);
    assert.equal(r.flashUsdMicroToRaw, undefined, "a fixed route is never re-sized");
  });

  it("a non-zero tout shrinks gemAmt so buyGem never pulls more DAI than was borrowed", () => {
    const facts = structuredClone(PROV.facts);
    facts.pools["eth-dai-usdc-mcdlitepsmusdca-univ3-100"].psmTout = "1000000000000000"; // 10 bp
    const r = buildDepegRoutes({ specs: POOLS, book: BOOK, facts }).routes["eth-dai-usdc-mcdlitepsmusdca-univ3-100:REDEEM_VIA_PSM"];
    const g = BigInt(r.steps[0].gemAmt);
    const pull = g * 10n ** 12n + (g * 10n ** 12n * 10n ** 15n) / 10n ** 18n;
    assert.ok(pull <= 10_000n * 10n ** 18n && (g + 1n) * 10n ** 12n * 1001n / 1000n > 10_000n * 10n ** 18n);
    facts.pools["eth-dai-usdc-mcdlitepsmusdca-univ3-100"].psmTout = ((1n << 256n) - 1n).toString();
    assert.equal(buildDepegRoutes({ specs: POOLS, book: BOOK, facts }).routes["eth-dai-usdc-mcdlitepsmusdca-univ3-100:REDEEM_VIA_PSM"], undefined, "HALTED redeem: no route");
  });
});

describe("W69 every route binds through the bot's own plan builder to the expected calldata", () => {
  for (const key of Object.keys(ROUTES)) {
    it(key, () => {
      const r = ROUTES[key];
      const plan = planFor(key);
      const res = build(plan);
      assert.equal(res.plans.length, 1, JSON.stringify(res.skipped));
      const bp = res.plans[0];
      assert.deepEqual([bp.to, bp.chainId, bp.kind, bp.value], [EXECUTOR, r.chainId, "V3", 0n]);
      const d = decodeBound(bp.data);
      const amount = r.flash.amount === "FROM_PLAN" ? plan.optimalFlashUsdMicro * BigInt(r.flashUsdMicroToRaw) : BigInt(r.flash.amount);
      assert.equal(d.profitToken, r.profitToken);
      assert.equal(d.minProfit, BigInt(r.minProfit));
      let steps = d.steps;
      if (r.flash.kind === "UNIV4") {
        assert.equal(d.path, "UNIV4_UNLOCK");
        assert.equal(d.provider, r.flash.provider);
        // take(loanToken, executor, amount) -> route steps -> sync(loanToken) -> settle() paying `amount`
        assert.deepEqual([sel(steps[0][6]), steps[0][0]], [SEL.v4Take, r.flash.provider]);
        assert.deepEqual(E.abiDecode(["address", "address", "uint256"], `0x${steps[0][6].slice(10)}`), [r.flash.loanToken, EXECUTOR, amount]);
        assert.deepEqual([sel(steps.at(-2)[6]), sel(steps.at(-1)[6]), steps.at(-1)[4]], [SEL.v4Sync, SEL.v4Settle, amount]);
        steps = steps.slice(1, -2);
      } else {
        assert.equal(d.path, "FLASH_STEPS");
        assert.deepEqual([d.kind, d.provider, d.loanToken, d.amount], [E.FLASH_KIND[r.flash.kind], r.flash.provider, r.flash.loanToken, amount]);
      }
      assert.equal(steps.length, r.steps.length);
      steps.forEach(([target, tokenIn, tokenOut, mode, amountIn, patchOffset, callData], i) => {
        const t = r.steps[i];
        assert.equal(mode, 0n);
        if (t.kind === "curveExchange") {
          assert.deepEqual([target, tokenIn, tokenOut, sel(callData), patchOffset], [t.pool, t.tokenIn, t.tokenOut, SEL.curveExchange, 68n]);
          const [ci, cj] = E.abiDecode(["int128", "int128", "uint256", "uint256"], `0x${callData.slice(10)}`);
          assert.deepEqual([ci, cj], [BigInt(t.i), BigInt(t.j)]);
        } else if (t.kind === "uniV3ExactInputSingle") {
          assert.deepEqual([target, tokenIn, tokenOut, sel(callData), patchOffset], [t.router, t.tokenIn, t.tokenOut, SEL.uniV3ExactInputSingle02, 132n]);
          const [[pIn, pOut, fee, recipient]] = E.abiDecode(["(address,address,uint24,address,uint256,uint256,uint160)"], `0x${callData.slice(10)}`);
          assert.deepEqual([pIn, pOut, fee, recipient], [t.tokenIn, t.tokenOut, BigInt(t.fee), EXECUTOR]);
        } else {
          assert.equal(t.kind, "psmBuyGem");
          assert.deepEqual([target, tokenIn, tokenOut, sel(callData), amountIn, patchOffset], [t.psm, t.inToken, t.gem, SEL.psmBuyGem, BigInt(t.amountIn), 0n]);
          assert.deepEqual(E.abiDecode(["address", "uint256"], `0x${callData.slice(10)}`), [EXECUTOR, BigInt(t.gemAmt)]);
        }
      });
      assert.ok(isBindableAtomicDepegRoute(routes.get(key.toLowerCase()), { executorByChain: EXEC, nativeUsdMicro: NATIVE_USD, tokenAllowlist: allow }));
      assert.ok(isDryRunAtomicDepegRoute(routes.get(key.toLowerCase()), { tokenAllowlist: allow }));
    });
  }
});

describe("W69 direction binding (resolveDepegRoute)", () => {
  const id = "eth-usdc-usdt-curve-4f493b-univ3-100";
  it("each scan direction binds its own route; a direction with no route binds nothing", () => {
    assert.equal(depegRouteForPlan(routes, { opportunityId: id, direction: "CURVE_TO_CLMM" }).steps[0].kind, "curveExchange");
    assert.equal(depegRouteForPlan(routes, { opportunityId: id, direction: "CLMM_TO_CURVE" }).steps[0].kind, "uniV3ExactInputSingle");
    assert.deepEqual(resolveDepegRoute(routes, { opportunityId: "eth-dai-usdc-mcdlitepsmusdca-univ3-100", direction: "MINT_VIA_PSM" }), { route: null, reason: "NO_EXECUTION_ROUTE" });
    const res = build({ opportunityId: "eth-dai-usdc-mcdlitepsmusdca-univ3-100", direction: "MINT_VIA_PSM", chainId: 1, optimalFlashUsdMicro: 1n });
    assert.deepEqual(res.skipped.map((s) => s.reason), ["NO_EXECUTION_ROUTE"]);
  });

  it("a plain-key route that declares the other direction is refused (ROUTE_DIRECTION_MISMATCH); without `direction` it binds any", () => {
    const { direction: _d, ...anyDir } = ROUTES[`${id}:CURVE_TO_CLMM`];
    const plain = loadDepegRoutes({ STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify({ [id]: ROUTES[`${id}:CURVE_TO_CLMM`] }) });
    const res = build({ opportunityId: id, direction: "CLMM_TO_CURVE", chainId: 1, optimalFlashUsdMicro: 1n }, { routes: plain });
    assert.deepEqual(res.skipped.map((s) => s.reason), ["ROUTE_DIRECTION_MISMATCH"]);
    const legacy = loadDepegRoutes({ STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify({ [id]: anyDir }) });
    assert.equal(build({ opportunityId: id, direction: "CLMM_TO_CURVE", chainId: 1, optimalFlashUsdMicro: 1n }, { routes: legacy }).plans.length, 1);
    const bogus = loadDepegRoutes({ STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify({ [id]: { ...anyDir, direction: 1 } }) });
    assert.equal(depegRouteForPlan(bogus, { opportunityId: id, direction: "1" }), null, "a non-string direction never matches");
  });

  it("selectDepegCycleRoutes keys this cycle's routes by opportunityId for the reconcile / sizing / bind helpers", () => {
    const plans = [{ opportunityId: id, direction: "CLMM_TO_CURVE" }, { opportunityId: "eth-dai-usdc-mcdlitepsmusdca-univ3-100", direction: "MINT_VIA_PSM" }];
    const cyc = selectDepegCycleRoutes(plans, routes);
    assert.deepEqual([...cyc.routes.keys()], [id]);
    assert.equal(cyc.routes.get(id), routes.get(`${id}:clmm_to_curve`));
    assert.deepEqual(cyc.skipped, []);
  });

  it("the gate / dry-run predicate is judged on the plan's own direction", () => {
    const pred = depegRoutePredicate(routes, (r) => r.direction === "CURVE_TO_CLMM");
    assert.equal(pred(id, "CURVE_TO_CLMM"), true);
    assert.equal(pred(id, "CLMM_TO_CURVE"), false);
    assert.equal(pred(id, undefined), false);
    assert.equal(pred("nope", "CURVE_TO_CLMM"), false);
  });

  it("the production sizer reads the route of the plan's direction and skips the fixed PSM route (NOT_SIZED)", async () => {
    const calls = [];
    const rpc = { chainId: 1, call: async (m, p) => (calls.push(m), m === "eth_chainId" ? "0x1" : (() => { throw new Error("no model -> never reached"); })()) };
    const sizing = createDepegProductionSizing({ routes, rpcByChain: new Map([["ethereum", rpc]]), nativeUsdFor: () => NATIVE_USD });
    const out = await sizing({ plans: [{ opportunityId: id, direction: "CLMM_TO_CURVE", chainId: 1, chainName: "ethereum" }, { opportunityId: "eth-dai-usdc-mcdlitepsmusdca-univ3-100", direction: "REDEEM_VIA_PSM", chainId: 1, chainName: "ethereum" }] });
    assert.equal(out.byOpportunity[id].vetoReason, "SIZING_MODEL_UNAVAILABLE", "a FROM_PLAN route is sized (here: no scanner model)");
    assert.equal(Object.hasOwn(out.byOpportunity, "eth-dai-usdc-mcdlitepsmusdca-univ3-100"), false, "a fixed route gets no sizing entry");
    assert.deepEqual(calls, []);
  });
});

describe("W69 existing gates still apply to the committed routes", () => {
  const key = "eth-usdc-usdt-curve-4f493b-univ3-100:CURVE_TO_CLMM";
  it("dropping USDT from the allowlist skips every USDT route (TOKEN_NOT_ALLOWLISTED); no allowlist binds nothing", () => {
    const usdt = tokenOf(1, "USDT").address;
    const narrowed = loadDepegTokenAllowlist({ STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify({ ...ALLOW, 1: ALLOW[1].filter((t) => t !== usdt) }) });
    assert.match(build(planFor(key), { tokenAllowlist: narrowed }).skipped[0].reason, /^TOKEN_NOT_ALLOWLISTED/);
    assert.match(build(planFor(key), { tokenAllowlist: null }).skipped[0].reason, /^TOKEN_ALLOWLIST_REQUIRED/);
  });
  it("no executor on the chain binds nothing; a gate-rejected plan binds nothing", () => {
    assert.match(build(planFor(key), { executorByChain: new Map() }).skipped[0].reason, /no V3 executor/);
    assert.equal(build(planFor(key), { acceptedIds: new Set() }).skipped[0].reason, "REDEMPTION_GATE_NOT_ACCEPTED");
  });
});

describe("W69 STABLE_DEPEG_*_FILE loader (resolveDepegTargetFiles)", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-depeg-files-"));
  const write = (name, text) => {
    const p = path.join(dir, name);
    fs.writeFileSync(p, text);
    return p;
  };
  const env0 = { STABLE_DEPEG_TOKEN_ALLOWLIST_FILE: T("token_allowlist.json"), STABLE_DEPEG_EXECUTION_ROUTES_FILE: T("depeg_routes.json"), OTHER: "x" };

  it("inlines both committed files, never mutates the input, and is idempotent", () => {
    const before = JSON.stringify(env0);
    const out = resolveDepegTargetFiles(env0);
    assert.equal(JSON.stringify(env0), before);
    assert.deepEqual(JSON.parse(out.STABLE_DEPEG_EXECUTION_ROUTES_JSON), ROUTES);
    assert.deepEqual(JSON.parse(out.STABLE_DEPEG_TOKEN_ALLOWLIST_JSON), ALLOW);
    assert.equal(out.STABLE_DEPEG_TOKEN_ALLOWLIST_FILE, undefined);
    assert.equal(out.STABLE_DEPEG_EXECUTION_ROUTES_FILE, undefined);
    assert.equal(out.OTHER, "x");
    assert.deepEqual(resolveDepegTargetFiles(out), out);
    const none = { STABLE_DEPEG_TOKEN_ALLOWLIST_FILE: "  ", STABLE_DEPEG_EXECUTION_ROUTES_JSON: "{}" };
    assert.equal(resolveDepegTargetFiles(none), none);
  });

  it("refuses: file + non-blank JSON, missing, not JSON, a directory, oversized, or a table its loader refuses", () => {
    assert.throws(() => resolveDepegTargetFiles({ ...env0, STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify(ALLOW) }), /STABLE_DEPEG_TOKEN_ALLOWLIST_FILE and a non-blank .*both set/);
    assert.throws(() => resolveDepegTargetFiles({ ...env0, STABLE_DEPEG_EXECUTION_ROUTES_JSON: "{}" }), /STABLE_DEPEG_EXECUTION_ROUTES_FILE and a non-blank .*both set/);
    assert.throws(() => resolveDepegTargetFiles({ STABLE_DEPEG_EXECUTION_ROUTES_FILE: path.join(dir, "missing.json") }), /unreadable or not JSON/);
    assert.throws(() => resolveDepegTargetFiles({ STABLE_DEPEG_EXECUTION_ROUTES_FILE: write("bad.json", "{not json") }), /unreadable or not JSON/);
    assert.throws(() => resolveDepegTargetFiles({ STABLE_DEPEG_TOKEN_ALLOWLIST_FILE: dir }), /must be a regular file/);
    assert.throws(() => resolveDepegTargetFiles({ STABLE_DEPEG_TOKEN_ALLOWLIST_FILE: write("big.json", `{"1":[]}${" ".repeat(DEPEG_TARGET_FILE_MAX_BYTES)}`) }), /over 262144 bytes/);
    assert.throws(() => resolveDepegTargetFiles({ STABLE_DEPEG_TOKEN_ALLOWLIST_FILE: write("addr.json", JSON.stringify({ 1: ["0xnot"] })) }), /refused by its loader/);
    assert.throws(() => resolveDepegTargetFiles({ STABLE_DEPEG_EXECUTION_ROUTES_FILE: write("arr.json", "[1]") }), /refused by its loader/);
    for (const err of [() => resolveDepegTargetFiles({ STABLE_DEPEG_EXECUTION_ROUTES_FILE: path.join(dir, "missing.json") })]) {
      assert.throws(err, (e) => e.code === "CONFIG_INVALID");
    }
  });

  it("refuses a symlink (a Windows junction where file symlinks need extra rights)", () => {
    const link = path.join(dir, "link.json");
    try {
      fs.symlinkSync(T("token_allowlist.json"), link);
    } catch {
      fs.mkdirSync(path.join(dir, "real"), { recursive: true });
      fs.symlinkSync(path.join(dir, "real"), link, "junction");
    }
    assert.throws(() => resolveDepegTargetFiles({ STABLE_DEPEG_TOKEN_ALLOWLIST_FILE: link }), /must not be a symlink/);
  });

  it("main() exits 2 before any I/O on a file + JSON pair, and runs a disarmed offline cycle with both committed files", async () => {
    let out = "";
    const stdout = { write: (s) => { out += s; } };
    const state = fs.mkdtempSync(path.join(os.tmpdir(), "w69-depeg-main-"));
    const noRpc = () => { throw new Error("no I/O expected"); };
    const both = { ...env0, STABLE_DEPEG_LIVE_ARMED: "0", STABLE_DEPEG_STATE_DIR: state, STABLE_DEPEG_EXECUTION_ROUTES_JSON: ROUTES_TEXT };
    assert.equal(await main(["--once"], { env: both, stdout, rpcFactory: noRpc, loadDotenv: false }), 2);
    assert.match(out, /refused: .*both set/);
    const cwd = process.cwd();
    process.chdir(ROOT);
    try {
      const ok = { ...env0, STABLE_DEPEG_LIVE_ARMED: "0", STABLE_DEPEG_STATE_DIR: state, STABLE_DEPEG_TOKEN_ALLOWLIST_FILE: "stablecoin_depeg_bot/targets/token_allowlist.json", STABLE_DEPEG_EXECUTION_ROUTES_FILE: "stablecoin_depeg_bot/targets/depeg_routes.json" };
      out = "";
      assert.equal(await main(["--once", "--sample"], { env: ok, stdout, loadDotenv: false }), 0);
      assert.match(out, /DRY RUN ONLY, STABLE_DEPEG_LIVE_ARMED=0/);
    } finally {
      process.chdir(cwd);
    }
  });
});

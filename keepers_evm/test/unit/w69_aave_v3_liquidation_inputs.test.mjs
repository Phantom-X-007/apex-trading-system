// W69 PR 2 (lane-b): Aave v3 liquidation sizing inputs at the borrower scan's pinned block. Offline mocks only.
// Every field comes from >= 2 distinct providers agreeing at one pinned block; a shared-field failure refuses every
// candidate of the chain, a candidate's own failure refuses only that candidate. Status only: nothing signs or sends.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as I from "../../aave_v3_liquidation_inputs.mjs";
import * as S from "../../aave_v3_borrower_scan.mjs";
import { AAVE_RULESET_V3_8, aaveCloseFactor, aaveLiquidationOutcome, aaveV38Executed, aaveV38StructuralRequests, sizeEvmFlashloanLiquidation } from "../../flashloan_cascade_planner.mjs";
import { main } from "../../keeper_runner.mjs";
import { FN_AGGREGATE3, MULTICALL3_ADDRESS, abiDecode, abiEncode, defineFn, makeFailoverRpc, openScanQuorum, toQuantity } from "../../../evm_hidden_edges_bot/rpc_and_safety.mjs";

const E8 = 10n ** 8n;
const addr = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const word = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
const HOSTS = ["https://rpc.alpha.invalid/k", "https://rpc.beta.invalid/k"];
const NOW_MS = 1_800_000_000_000;
const NOW_S = BigInt(NOW_MS / 1000);
const D1 = S.AAVE_V3_DEPLOYMENTS[1];
const P1 = I.AAVE_V3_PERIPHERY[1];
const HEAD = D1.startBlock + 1_000n;
const HASH = `0x${"ab".repeat(32)}`;
const [WETH, USDC, WBTC] = [P1.weth, addr(0xa0b8), addr(0x2260)];
const LIQ = addr(0x1002); // no eMode: WETH + WBTC collateral, USDC debt
const EM = addr(0x1003); // eMode 1 (WETH on its collateral bitmap), WETH collateral, USDC debt
const EM_OFF = addr(0x1004); // eMode 1, WBTC collateral (NOT on the bitmap): the reserve's bonus applies
const HF = 970_000_000_000_000_000n;
const REVERT = Symbol("revert");
const SEND_METHODS = /send|sign|Bundle|PrivateTransaction/i;

const cfgWord = ({ bonus, decimals, active = true, paused = false, flash = true, frozen = false, lpf = 1_000n }) =>
  8_000n | (8_250n << 16n) | (bonus << 32n) | (decimals << 48n) | ((active ? 1n : 0n) << 56n) | ((frozen ? 1n : 0n) << 57n) | ((paused ? 1n : 0n) << 60n) | ((flash ? 1n : 0n) << 63n) | (lpf << 152n);
const ucfg = ({ coll = [], debt = [] }) => [...coll.map((id) => 1n << (2n * id + 1n)), ...debt.map((id) => 1n << (2n * id))].reduce((a, b) => a | b, 0n);
const user = (config, eMode, coll, debt, totalDebtBase) => ({ config, eMode, coll, debt, row: [40_000n * E8, totalDebtBase, 0n, 8_250n, 8_000n, HF] });
function chain() {
  return {
    revision: 12n, pool: D1.pool, oracle: P1.oracle, pdp: P1.dataProvider, baseUnit: E8, premium: 5n,
    reserves: [
      { asset: WETH, id: 0n, aToken: addr(0xa0), vDebt: addr(0xd0), cfg: { bonus: 10_500n, decimals: 18n }, tokenDecimals: 18n, price: 3_000n * E8, grace: 0n, virtual: 10n ** 24n },
      { asset: USDC, id: 1n, aToken: addr(0xa1), vDebt: addr(0xd1), cfg: { bonus: 10_450n, decimals: 6n }, tokenDecimals: 6n, price: E8, grace: 0n, virtual: 10n ** 12n },
      { asset: WBTC, id: 2n, aToken: addr(0xa2), vDebt: addr(0xd2), cfg: { bonus: 10_650n, decimals: 8n }, tokenDecimals: 8n, price: 60_000n * E8, grace: 0n, virtual: 10n ** 10n },
    ],
    eModes: new Map([[1, { cfg: [9_300n, 9_500n, 10_100n], bitmap: 1n }]]),
    users: new Map([
      [LIQ, user(ucfg({ coll: [0n, 2n], debt: [1n] }), 0n, { [WETH]: 10n ** 19n, [WBTC]: 10n ** 7n }, { [USDC]: 28_000n * 10n ** 6n }, 28_000n * E8)],
      [EM, user(ucfg({ coll: [0n], debt: [1n] }), 1n, { [WETH]: 10n ** 19n }, { [USDC]: 28_000n * 10n ** 6n }, 28_000n * E8)],
      [EM_OFF, user(ucfg({ coll: [2n], debt: [1n] }), 1n, { [WBTC]: 10n ** 7n }, { [USDC]: 5_000n * 10n ** 6n }, 5_000n * E8)],
    ]),
  };
}

const SEL = new Map([...Object.entries(I.FN), ["account", S.GET_USER_ACCOUNT_DATA_FN]].map(([k, fn]) => [fn.selector.toLowerCase(), [k, fn]]));
const MC3_VIEWS = new Map(["getChainId()", "getBlockNumber()", "getCurrentBlockTimestamp()", "getBasefee()"].map((sig) => [defineFn(sig, [], ["uint256"]).selector.toLowerCase(), sig]));
function answer(st, target, name, args) {
  const res = (a) => st.reserves.find((r) => r.asset === a);
  const u = st.users.get(args[0]);
  switch (name) {
    case "revision": return [st.revision];
    case "getPool": return [st.pool];
    case "getPriceOracle": return [st.oracle];
    case "getPoolDataProvider": return [st.pdp];
    case "reservesList": return [st.reserves.map((r) => r.asset)];
    case "premium": return [st.premium];
    case "baseUnit": return [st.baseUnit];
    case "prices": return [args[0].map((a) => res(a).price)];
    case "reserveData": { const r = res(args[0]); return [cfgWord(r.cfg), 0n, 0n, 0n, 0n, 0n, 0n, r.id, r.aToken, addr(0), r.vDebt, addr(0), 0n, 0n, 0n]; }
    case "grace": return [res(args[0]).grace];
    case "virtualBalance": return [res(args[0]).virtual];
    case "decimals": return [res(target).tokenDecimals];
    case "totalSupply": return [st.reserves.find((r) => r.aToken === target).supply ?? 10n ** 30n];
    case "eModeConfig": return st.eModes.get(Number(args[0]))?.cfg ?? [0n, 0n, 0n];
    case "eModeBitmap": return [st.eModes.get(Number(args[0]))?.bitmap ?? 0n];
    case "userConfig": return [u?.config ?? 0n];
    case "userEMode": return [u?.eMode ?? 0n];
    case "account": return u?.row ?? [0n, 0n, 0n, 0n, 0n, (1n << 256n) - 1n];
    case "balanceOf": {
      const under = st.reserves.find((r) => r.asset === target); // underlying.balanceOf(aToken): the reserve's cash
      if (under) return [args[0] === under.aToken ? under.cash ?? under.virtual : 0n];
      const a = st.reserves.find((r) => r.aToken === target);
      const d = st.reserves.find((r) => r.vDebt === target);
      return [(a ? u?.coll[a.asset] : u?.debt[d.asset]) ?? 0n];
    }
    default: throw new Error(`unmocked ${name}`);
  }
}
/** One provider over the shared chain truth `st`; `lie(name, target, args, value)` rewrites its own answers. */
function node(st, { lie = null } = {}) {
  const n = {
    lie, calls: 0, inFlight: 0, peak: 0, methods: [], refuseUser: null,
    async call(method, params = []) {
      n.methods.push(method);
      if (method === "eth_chainId") return "0x1";
      const [head, hash, baseFee] = [st.head ?? HEAD, st.hash ?? HASH, st.baseFee ?? 7n];
      if (method === "eth_blockNumber") return toQuantity(head);
      if (method === "eth_getBlockByNumber") return { number: toQuantity(head), hash, timestamp: toQuantity(NOW_S), baseFeePerGas: toQuantity(baseFee) };
      if (method === "eth_getLogs") {
        return [...st.users.keys()].map((who, k) => ({ address: D1.pool, topics: [S.AAVE_V3_BORROW_TOPIC0, word(USDC), word(who), word(addr(0))], blockNumber: toQuantity(D1.startBlock + 10n + BigInt(k)), data: "0x" }))
          .filter((l) => BigInt(l.blockNumber) >= BigInt(params[0].fromBlock) && BigInt(l.blockNumber) <= BigInt(params[0].toBlock));
      }
      assert.equal(method, "eth_call");
      n.calls++;
      n.peak = Math.max(n.peak, ++n.inFlight);
      await new Promise((r) => setTimeout(r, 5));
      n.inFlight--;
      if (params[1]?.blockHash !== hash) throw new Error("header not found");
      if (n.refuseUser && params[0].data.toLowerCase().includes(n.refuseUser.slice(2))) throw new Error("header not found");
      const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
      return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , cd]) => {
        const sel = cd.slice(0, 10).toLowerCase();
        const view = String(target).toLowerCase() === MULTICALL3_ADDRESS ? MC3_VIEWS.get(sel) : null;
        if (view) return [true, abiEncode(["uint256"], [view === "getChainId()" ? 1n : view === "getBlockNumber()" ? head : view === "getBasefee()" ? baseFee : NOW_S])];
        const [name, fn] = SEL.get(sel);
        const args = abiDecode(fn.inTypes, `0x${cd.slice(10)}`);
        let v = answer(st, String(target).toLowerCase(), name, args);
        if (n.lie) v = n.lie(name, String(target).toLowerCase(), args, v);
        return v === REVERT ? [false, "0x"] : [true, abiEncode(fn.outTypes, v)];
      })]);
    },
  };
  return n;
}
const rpcOver = (nodes) => makeFailoverRpc(HOSTS, { expectChainId: 1, retries: 0, clientFactory: (u) => nodes[HOSTS.indexOf(u)] });
const quorumOf = (nodes) => openScanQuorum(rpcOver(nodes), { chainId: 1, nowMs: NOW_MS, maxHeadLagS: 30, concurrency: 64 });
const cand = (st, who) => ({ borrower: who, totalDebtBase: st.users.get(who).row[1], healthFactor: HF });
async function size(st, nodes, who = [LIQ, EM, EM_OFF], sizer = I.createAaveV3Sizer()) {
  const out = await sizer({ quorum: await quorumOf(nodes), chainId: 1, deployment: D1, candidates: who.map((w) => cand(st, w)) });
  return { ...out, by: Object.fromEntries(who.map((w, i) => [w, out.results[i]])) };
}
const floorDiv = (a, b) => a / b;
const ceilDiv = (a, b) => (a + b - 1n) / b;

// =====================================================================================================================
describe("W69 Aave v3 sizing: reserve configuration bitmap (real mainnet words)", () => {
  it("decodes Ethereum Core words read at block 26589619 exactly as AaveProtocolDataProvider reports them", () => {
    // Pool.getConfiguration(asset) and PoolDataProvider 0x0a16…becd getReserveConfigurationData / getLiquidationProtocolFee,
    // both read at block 26589619 (hash 0xca3b42d9…c83d268df) on 2 public providers, 2026-12-09.
    const REAL = [
      ["WETH", 0x100000000000000000000107d00002625a00001dc13005dc8512290420d01fa4n, { decimals: 18n, ltv: 8_100n, liquidationThreshold: 8_400n, liquidationBonus: 10_500n, reserveFactor: 1_500n, borrowingEnabled: true, active: true, frozen: false, paused: false, liquidationProtocolFee: 2_000n }],
      ["wstETH", 0x100000000000000000000107d00001228700000017700dac8112296820081edcn, { decimals: 18n, ltv: 7_900n, liquidationThreshold: 8_200n, liquidationBonus: 10_600n, reserveFactor: 3_500n, borrowingEnabled: false, active: true, frozen: false, paused: false, liquidationProtocolFee: 2_000n }],
      ["WBTC", 0x100000000000000000000007d0000009c400000003e813888508290421341fa4n, { decimals: 8n, ltv: 8_100n, liquidationThreshold: 8_500n, liquidationBonus: 10_500n, reserveFactor: 5_000n, borrowingEnabled: true, active: true, frozen: false, paused: false, liquidationProtocolFee: 2_000n }],
    ];
    for (const [name, w, want] of REAL) {
      const got = I.decodeReserveConfiguration(w);
      for (const [k, v] of Object.entries(want)) assert.equal(got[k], v, `${name}.${k}`);
    }
    assert.throws(() => I.decodeReserveConfiguration(1n << 256n), /RESERVE_CONFIG_INVALID/);
    assert.throws(() => I.decodeReserveConfiguration(5), /RESERVE_CONFIG_INVALID/);
  });
});

describe("W69 Aave v3 sizing: v3.8 close factor (LiquidationLogic.sol:247-279, feat/V3.8)", () => {
  const p = ({ debt = 28_000n * 10n ** 6n, dPrice = E8, coll = 10n ** 19n, cPrice = 3_000n * E8, hf = HF, total = 28_000n * E8 } = {}) => ({
    ruleset: AAVE_RULESET_V3_8, totalDebtBase: total, hf,
    debt: { unit: 10n ** 6n, price: dPrice, userDebt: debt }, collateral: { unit: 10n ** 18n, price: cPrice, userBalance: coll, bonus: 10_500n, protocolFeeBps: 1_000n },
  });
  it("HF == 0.95e18 is 100 %, one wei above is 50 % (strict >)", () => {
    assert.equal(aaveCloseFactor(p({ hf: 950_000_000_000_000_000n })).closeFactorBps, 10_000n);
    assert.equal(aaveCloseFactor(p({ hf: 950_000_000_000_000_000n })).maxLiquidatableDebt, 28_000n * 10n ** 6n);
    assert.equal(aaveCloseFactor(p({ hf: 950_000_000_000_000_001n })).closeFactorBps, 5_000n);
    assert.equal(aaveCloseFactor(p({ hf: 950_000_000_000_000_001n })).maxLiquidatableDebt, 14_000n * 10n ** 6n);
  });
  it("$2,000 dust rule on each side: collateral 2000e8 -> 50 %, 2000e8 - 1 -> 100 %; debt in base rounds UP", () => {
    const at = (coll) => aaveCloseFactor(p({ coll, debt: 3_000n * 10n ** 6n, total: 3_000n * E8 })).closeFactorBps;
    const exact = (2_000n * E8 * 10n ** 18n) / (3_000n * E8); // floor -> 1999.99999999$ ; +1 -> >= $2,000
    assert.equal(at(exact + 1n), 5_000n);
    assert.equal(at(exact), 10_000n);
    // debt 2,000.000020 at 0.99999999: floor is 1999.99999999$ (< $2,000) but mulDivCeil is exactly $2,000 -> 50 %
    const q = p({ debt: 2_000_000_020n, dPrice: 99_999_999n, total: 2_000n * E8 });
    assert.equal((q.debt.userDebt * q.debt.price) / q.debt.unit, 2_000n * E8 - 1n);
    assert.equal(aaveCloseFactor(q).closeFactorBps, 5_000n);
    assert.equal(aaveCloseFactor({ ...q, ruleset: undefined }).closeFactorBps, 10_000n, "the legacy (floor) rule would say 100 %");
  });
  it("50 % is of the ACCOUNT's total debt: a reserve holding <= half of it is fully liquidatable", () => {
    assert.equal(aaveCloseFactor(p({ total: 56_000n * E8 })).maxLiquidatableDebt, 28_000n * 10n ** 6n);
    // total - 2: half (percentMul, half-up) = 28000e8 - 1 < reserve debt $28,000 -> capped at floor(half / price)
    assert.equal(aaveCloseFactor(p({ total: 56_000n * E8 - 2n })).maxLiquidatableDebt, 28_000n * 10n ** 6n - 1n);
  });
});

describe("W69 Aave v3 sizing: pinned 2-provider reads -> planner input -> status-only plan", () => {
  it("honest baseline: exact pair, close factor, v3.8 seizure, Aave flash fee and the swap leg requirement", async () => {
    const st = chain();
    const { by, timing } = await size(st, [node(st), node(st)]);
    const r = by[LIQ];
    assert.equal(r.status, "SIZED", r.error);
    assert.equal(timing.sizingRounds, 3, "first cycle: 2 catalog rounds + the sizing round");
    assert.deepEqual([r.debtAsset, r.collateralAsset, r.eModeCategory, r.liquidationBonusBps], [USDC, WETH, 0n, 10_500n]);
    assert.equal(r.closeFactorBps, 5_000n);
    assert.equal(r.maxLiquidatableDebt, 14_000n * 10n ** 6n); // 50 % of total debt $28,000, in USDC
    // independent v3.8 arithmetic: percentMulFloor bonus, percentDivFloor / percentMulCeil protocol fee
    const v38 = (x) => {
      const seized = floorDiv(floorDiv(E8 * x * 10n ** 18n, 3_000n * E8 * 10n ** 6n) * 10_500n, 10_000n);
      const fee = ceilDiv((seized - floorDiv(seized * 10_000n, 10_500n)) * 1_000n, 10_000n);
      return { seized, fee };
    };
    assert.equal(v38(14_000n * 10n ** 6n).seized - v38(14_000n * 10n ** 6n).fee, 4_876_666_666_666_666_665n); // at the max
    // the planner takes the smallest x on the top net plateau (the oracle-mark output rounds to whole USDC units)
    const x = r.plan.debtToCover;
    assert.ok(x <= 14_000n * 10n ** 6n && x > 14_000n * 10n ** 6n - 100n, String(x));
    const { seized, fee } = v38(x);
    assert.equal(r.plan.borrowAmount, x);
    assert.equal(r.plan.collateralSeized, seized - fee);
    assert.equal(r.plan.protocolFee, fee);
    assert.equal(r.plan.lender, "AAVE_V3");
    assert.equal(r.plan.flashFee, ceilDiv(x * 5n, 10_000n));
    assert.equal(r.plan.grossBonusBase, floorDiv((seized - fee) * 3_000n * E8, 10n ** 18n) - ceilDiv(x * E8, 10n ** 6n));
    assert.ok(r.plan.grossBonusBase > 62_999_000_000n && r.plan.grossBonusBase <= 62_999_999_999n); // ~$629.99
    const mark = floorDiv((seized - fee) * 3_000n * E8 * 10n ** 6n, E8 * 10n ** 18n);
    assert.ok(r.plan.swapLeg.oracleMarkOut <= mark && r.plan.swapLeg.oracleMarkOut >= mark - 1n);
    assert.deepEqual([r.plan.swapLeg.model, r.plan.swapLeg.sell, r.plan.swapLeg.buy, r.plan.swapLeg.amountIn], ["ORACLE_MARK", WETH, USDC, seized - fee]);
    assert.equal(r.plan.swapLeg.breakevenOut, r.plan.borrowAmount + r.plan.flashFee + r.plan.gasCostDebt);
    assert.equal(r.profitableAtOracleMark, true);
    assert.equal(JSON.stringify(r, (_k, v) => (typeof v === "bigint" ? v.toString() : v)).match(/signer|livePlan|rawTx|signature/i), null);
  });

  it("eMode: the category bonus when the collateral is on its bitmap, the reserve bonus when it is not", async () => {
    const st = chain();
    const { by } = await size(st, [node(st), node(st)]);
    assert.deepEqual([by[EM].status, by[EM].eModeCategory, by[EM].liquidationBonusBps, by[EM].collateralAsset], ["SIZED", 1n, 10_100n, WETH]);
    assert.deepEqual([by[EM_OFF].status, by[EM_OFF].eModeCategory, by[EM_OFF].liquidationBonusBps, by[EM_OFF].collateralAsset], ["SIZED", 1n, 10_650n, WBTC]);
    assert.ok(by[EM].plan.grossBonusBase < by[LIQ].plan.grossBonusBase, "1 % eMode bonus < 5 % reserve bonus");
  });

  it("steady state: ONE parallel round per provider for all candidates (shared chunk + one chunk per candidate in flight together)", async () => {
    const st = chain();
    const nodes = [node(st), node(st)];
    const sizer = I.createAaveV3Sizer();
    await size(st, nodes, [LIQ, EM, EM_OFF], sizer);
    const before = nodes.map((n) => n.calls);
    nodes.forEach((n) => (n.peak = 0));
    const { timing, by } = await size(st, nodes, [LIQ, EM, EM_OFF], sizer);
    assert.equal(timing.sizingRounds, 1);
    assert.equal(by[LIQ].status, "SIZED");
    nodes.forEach((n, k) => {
      assert.equal(n.calls - before[k], 4, "1 shared + 3 candidate batches");
      assert.equal(n.peak, 4, "all in flight at once");
    });
  });

  it("provider disagreement on ANY field: shared -> every candidate refused; a candidate's own -> only that one", async () => {
    const shared = {
      prices: (v) => [v[0].map((x, i) => (i === 0 ? x + 1n : x))], reserveData: (v) => [v[0] + (1n << 32n), ...v.slice(1)], eModeConfig: (v) => [v[0], v[1], v[2] + 1n],
      eModeBitmap: (v) => [v[0] ^ 4n], premium: (v) => [v[0] + 1n], grace: (v) => [v[0] + 1n], virtualBalance: (v) => [v[0] - 1n], baseUnit: (v) => [v[0] * 10n],
      reservesList: (v) => [[...v[0]].reverse()], getPriceOracle: () => [addr(0xbad)], revision: () => [13n], decimals: () => [6n],
    };
    for (const [field, f] of Object.entries(shared)) {
      const st = chain();
      const { by } = await size(st, [node(st), node(st, { lie: (n, _t, _a, v) => (n === field ? f(v) : v) })]);
      for (const w of [LIQ, EM, EM_OFF]) assert.equal(by[w].status, "SIZING_STATE_MISMATCH", `${field}: ${w}`);
    }
    const own = { balanceOf: (v) => [v[0] + 1n], userConfig: (v) => [v[0] | 1n], userEMode: () => [2n] };
    for (const [field, f] of Object.entries(own)) {
      const st = chain();
      const { by } = await size(st, [node(st), node(st, { lie: (n, _t, a, v) => (n === field && a[0] === LIQ ? f(v) : v) })]);
      assert.equal(by[LIQ].status, "SIZING_STATE_MISMATCH", field);
      assert.equal(by[EM].status, "SIZED", `${field}: EM unaffected`);
      assert.equal(by[EM_OFF].status, "SIZED", `${field}: EM_OFF unaffected`);
    }
  });

  it("an unconfirmed pin for one candidate's batch refuses only that candidate", async () => {
    const st = chain();
    const nodes = [node(st), node(st)];
    nodes[1].refuseUser = EM; // provider B does not have the pinned block for EM's batch (treated as off the canonical chain)
    const { by } = await size(st, nodes);
    assert.equal(by[EM].status, "SCAN_BLOCK_NOT_CANONICAL");
    assert.equal(by[LIQ].status, "SIZED");
  });

  it("price 0 or missing, decimals mismatch, revert, wiring and revision changes are refused with named codes", async () => {
    const run = async (mut, lie = null) => {
      const st = chain();
      mut(st);
      return (await size(st, [node(st, { lie }), node(st, { lie })])).by;
    };
    let by = await run((st) => (st.reserves[2].price = 0n)); // WBTC price 0: LIQ and EM_OFF use it, EM does not
    assert.deepEqual([by[LIQ].status, by[EM_OFF].status, by[EM].status], ["ORACLE_PRICE_ZERO", "ORACLE_PRICE_ZERO", "SIZED"]);
    by = await run((st) => (st.reserves[2].tokenDecimals = 18n)); // bitmap says 8
    assert.deepEqual([by[LIQ].status, by[EM_OFF].status, by[EM].status], ["RESERVE_DECIMALS_MISMATCH", "RESERVE_DECIMALS_MISMATCH", "SIZED"]);
    by = await run(() => {}, (n, _t, _a, v) => (n === "prices" ? [v[0].slice(1)] : v));
    assert.equal(by[LIQ].status, "ORACLE_PRICES_LENGTH_MISMATCH");
    by = await run(() => {}, (n, _t, _a, v) => (n === "grace" ? REVERT : v));
    assert.deepEqual([by[LIQ].status, by[EM].status], ["SIZING_FIELD_MISSING", "SIZING_FIELD_MISSING"]);
    by = await run(() => {}, (n, t, a, v) => (n === "balanceOf" && a[0] === LIQ && t === addr(0xa2) ? REVERT : v));
    assert.deepEqual([by[LIQ].status, by[EM].status], ["SIZING_FIELD_MISSING", "SIZED"]);
    by = await run((st) => (st.oracle = addr(0xbad)));
    assert.equal(by[EM].status, "AAVE_WIRING_CHANGED");
    by = await run((st) => (st.revision = 13n));
    assert.equal(by[EM].status, "POOL_REVISION_UNSUPPORTED");
    by = await run((st) => (st.baseUnit = 10n ** 18n));
    assert.equal(by[EM].status, "ORACLE_BASE_UNIT_UNSUPPORTED");
    by = await run((st) => (st.reserves[0].cfg.paused = true)); // WETH paused: LIQ falls back to WBTC, EM has no open pair
    assert.deepEqual([by[LIQ].status, by[LIQ].collateralAsset, by[EM].status], ["SIZED", WBTC, "NO_LIQUIDATABLE_PAIR"]);
    by = await run((st) => (st.reserves[1].grace = NOW_S)); // USDC grace period until the pinned block's timestamp
    assert.equal(by[LIQ].status, "NO_LIQUIDATABLE_PAIR");
  });

  it("an eMode missing from the catalog refuses that candidate and re-reads the catalog next cycle", async () => {
    const st = chain();
    const nodes = [node(st), node(st)];
    const sizer = I.createAaveV3Sizer();
    await size(st, nodes, [LIQ], sizer);
    st.eModes.set(7, { cfg: [9_000n, 9_300n, 10_200n], bitmap: 1n });
    st.users.get(EM).eMode = 7n;
    const a = await size(st, nodes, [EM, LIQ], sizer);
    assert.deepEqual([a.by[EM].status, a.by[LIQ].status, a.timing.sizingRounds], ["EMODE_UNKNOWN", "SIZED", 1]);
    const b = await size(st, nodes, [EM], sizer);
    assert.deepEqual([b.by[EM].status, b.by[EM].liquidationBonusBps, b.timing.sizingRounds], ["SIZED", 10_200n, 3]);
  });

  it("the replayed planner outcome never seizes more than the v3.8 formula allows", () => {
    const p = { ruleset: AAVE_RULESET_V3_8, totalDebtBase: 28_000n * E8, hf: HF, debt: { unit: 10n ** 6n, price: E8, userDebt: 28_000n * 10n ** 6n }, collateral: { unit: 10n ** 8n, price: 60_000n * E8, userBalance: 10n ** 7n, bonus: 10_650n, protocolFeeBps: 1_000n } };
    const o = aaveLiquidationOutcome(p, 14_000n * 10n ** 6n, 14_000n * 10n ** 6n); // capped by the 0.1 WBTC balance
    assert.equal(o.collateralToLiquidator + o.protocolFee, 10n ** 7n);
    assert.equal(o.debtToCover, ceilDiv(floorDiv(60_000n * E8 * 10n ** 7n * 10n ** 6n, E8 * 10n ** 8n) * 10_000n, 10_650n));
  });
});

describe("W69 Aave v3 sizing round 2 (Codex REQUEST_CHANGES at bcf1568a): executable amounts, pinned values, flash source, rounding", () => {
  const DUST = addr(0x1005); // $5,000 USDC debt; 1 WETH ($3,000, 10 % bonus) and 0.1 WBTC ($6,000, 8 % bonus); no protocol fee
  const dustChain = () => {
    const st = chain();
    st.reserves[0].cfg = { bonus: 11_000n, decimals: 18n, lpf: 0n };
    st.reserves[2].cfg = { bonus: 10_800n, decimals: 8n, lpf: 0n };
    st.users.set(DUST, user(ucfg({ coll: [0n, 2n], debt: [1n] }), 0n, { [WETH]: 10n ** 18n, [WBTC]: 10n ** 7n }, { [USDC]: 5_000n * 10n ** 6n }, 5_000n * E8));
    return st;
  };
  const pairP = (coll, price, unit, bonus) => ({
    ruleset: AAVE_RULESET_V3_8, totalDebtBase: 5_000n * E8, hf: HF,
    debt: { unit: 10n ** 6n, price: E8, userDebt: 5_000n * 10n ** 6n }, collateral: { unit, price, userBalance: coll, bonus, protocolFeeBps: 0n },
  });
  const grossAt = (p, x, cPrice, cUnit) => {
    const o = aaveLiquidationOutcome(p, 2_500n * 10n ** 6n, x);
    return floorDiv(o.collateralToLiquidator * cPrice, cUnit) - ceilDiv(o.debtToCover * E8, 10n ** 6n);
  };

  it("1. pairs rank on what v3.8 executes after the close-factor cap AND the dust rule: WBTC ($199.99 at the cap) beats WETH ($249.99 at the cap, but it leaves $250 of WETH and reverts; dust-safe it is $181.81)", async () => {
    const pWeth = pairP(10n ** 18n, 3_000n * E8, 10n ** 18n, 11_000n);
    const pWbtc = pairP(10n ** 7n, 60_000n * E8, 10n ** 8n, 10_800n);
    const cap = 2_500n * 10n ** 6n;
    assert.equal(aaveCloseFactor(pWeth).maxLiquidatableDebt, cap);
    assert.equal(aaveLiquidationOutcome(pWeth, cap, cap).dustRevert, true, "WETH at the cap: MUST_NOT_LEAVE_DUST (LiquidationLogic.sol:299-325)");
    assert.equal(aaveLiquidationOutcome(pWbtc, cap, cap).dustRevert, false);
    assert.ok(grossAt(pWeth, cap, 3_000n * E8, 10n ** 18n) > grossAt(pWbtc, cap, 60_000n * E8, 10n ** 8n), "pre-dust ranking would pick WETH");
    const st = dustChain();
    const { by } = await size(st, [node(st), node(st)], [DUST]);
    const r = by[DUST];
    assert.equal(r.status, "SIZED", r.error);
    assert.deepEqual([r.debtAsset, r.collateralAsset, r.liquidationBonusBps], [USDC, WBTC, 10_800n]);
    // round 3: the exact search keeps the cap's proceeds level at a smaller request ($199.9998 > $199.9994 at the cap)
    assert.ok(r.pairBonusBase >= grossAt(pWbtc, cap, 60_000n * E8, 10n ** 8n));
    assert.equal(r.pairBonusBase, 19_999_980_000n);
    assert.equal(r.pairNetBase, referenceNet(pWbtc, aaveV38Executed(pWbtc, r.pairDebtToCover), 5n), "the recorded request replays to the recorded net");
    assert.ok(r.plan.grossBonusBase > 18_181_818_109n, "the WBTC plan beats WETH's best dust-safe plan ($181.81818109)");
  });

  it("2. a warm catalog never supplies a sized value: decimals are re-read at the NEW pin; a provider split there refuses the chain, an agreed change is used", async () => {
    let split = false;
    const st = chain();
    const nodes = [node(st), node(st, { lie: (n, t, _a, v) => (split && n === "decimals" && t === WBTC ? [18n] : v) })];
    const sizer = I.createAaveV3Sizer();
    const first = await size(st, nodes, [LIQ, EM, EM_OFF], sizer);
    assert.equal(first.by[LIQ].status, "SIZED");
    st.head = HEAD + 1n;
    st.hash = `0x${"cd".repeat(32)}`;
    split = true;
    const second = await size(st, nodes, [LIQ, EM, EM_OFF], sizer);
    assert.equal(second.timing.sizingRounds, 1, "warm catalog: the decimals ride in the one sizing round");
    for (const w of [LIQ, EM, EM_OFF]) assert.equal(second.by[w].status, "SIZING_STATE_MISMATCH", w);
    split = false;
    st.reserves[2].tokenDecimals = 18n; // both providers agree on the new value: this round's value is used, not the cache's 8
    const third = await size(st, nodes, [LIQ, EM, EM_OFF], sizer);
    assert.deepEqual([third.by[LIQ].status, third.by[EM_OFF].status, third.by[EM].status], ["RESERVE_DECIMALS_MISMATCH", "RESERVE_DECIMALS_MISMATCH", "SIZED"]);
  });

  it("3. the Pool flash source is read from the pinned configuration word: bit 63 off, or no capacity, is refused by name; aToken totalSupply caps the borrow; frozen blocks nothing", async () => {
    let st = chain();
    st.reserves[1].cfg.flash = false; // USDC: every candidate's only debt
    let { by } = await size(st, [node(st), node(st)]);
    for (const w of [LIQ, EM, EM_OFF]) assert.equal(by[w].status, "FLASHLOAN_DISABLED", w);
    st = chain();
    st.reserves[1].virtual = 0n;
    ({ by } = await size(st, [node(st), node(st)]));
    assert.equal(by[LIQ].status, "FLASHLOAN_NO_CAPACITY");
    st = chain();
    st.reserves[1].supply = 5_000n * 10n ** 6n; // ValidationLogic.sol:236 totalSupply() >= amount
    ({ by } = await size(st, [node(st), node(st)]));
    assert.equal(by[LIQ].status, "SIZED", by[LIQ].error);
    // reach = 5,000 USDC: WBTC's dust-safe size there (~$4,694.84, leaving $1,000 of WBTC) still beats WETH's 5 %
    assert.equal(by[LIQ].collateralAsset, WBTC);
    assert.ok(by[LIQ].plan.borrowAmount <= 5_000n * 10n ** 6n && by[LIQ].plan.borrowAmount > 4_690n * 10n ** 6n, String(by[LIQ].plan.borrowAmount));
    st = chain();
    st.reserves[0].cfg.frozen = true;
    st.reserves[1].cfg.frozen = true;
    ({ by } = await size(st, [node(st), node(st)]));
    assert.deepEqual([by[LIQ].status, by[LIQ].collateralAsset, by[LIQ].plan.lender], ["SIZED", WETH, "AAVE_V3"]);
    assert.equal(I.decodeReserveConfiguration(1n << 63n).flashLoanEnabled, true);
    assert.equal(I.decodeReserveConfiguration((1n << 63n) - 1n).flashLoanEnabled, false);
  });

  it("4. gas rounds UP once over the exact WETH/debt ratio (3000.00000050 $/ETH, 1e6 gas at 1 gwei -> 3,000,001 USDC units, not 3,000,000)", async () => {
    const st = chain();
    st.reserves[0].price = 300_000_000_050n;
    st.baseFee = 10n ** 9n;
    const { by } = await size(st, [node(st), node(st)]);
    for (const w of [LIQ, EM, EM_OFF]) {
      assert.equal(by[w].status, "SIZED", by[w].error);
      assert.equal(by[w].plan.gasCostDebt, ceilDiv(I.AAVE_V3_LIQUIDATION_GAS_UNITS * 10n ** 9n * 300_000_000_050n * 10n ** 6n, 10n ** 18n * E8));
      assert.equal(by[w].plan.gasCostDebt, 3_000_001n, w);
      assert.equal(by[w].plan.swapLeg.breakevenOut, by[w].plan.borrowAmount + by[w].plan.flashFee + 3_000_001n);
    }
    assert.deepEqual(I.aaveV3GasCostDebt({ wethPrice: 300_000_000_050n, debtPrice: E8, debtUnit: 10n ** 6n, gasUnits: 1_000_000n, gasPriceWei: 10n ** 9n }), { gasCostDebt: 3_000_001n, debtUnitsPerEth: 3_000_000_001n });
  });

  it("follow-up: a zero WETH price refuses every candidate as WETH_PRICE_ZERO, including WBTC/USDC borrowers that hold no WETH", async () => {
    const st = chain();
    st.reserves[0].price = 0n;
    const { by } = await size(st, [node(st), node(st)]);
    for (const w of [LIQ, EM, EM_OFF]) assert.equal(by[w].status, "WETH_PRICE_ZERO", w);
    assert.throws(() => I.aaveV3GasCostDebt({ wethPrice: 0n, debtPrice: E8, debtUnit: 10n ** 6n, gasUnits: 1n, gasPriceWei: 1n }), /WETH_PRICE_ZERO/);
  });
});

// =====================================================================================================================
// Round 3 (Codex REQUEST_CHANGES at 5c436263): limits apply to aaveV38Executed's OUTPUTS, never to the request.
// A brute-force REFERENCE that shares nothing with the chooser but aaveV38Executed's steps 1-5 (called WITHOUT the
// collateral liquidity): it enumerates every pair and requested amounts (every integer when the cap is small, else a
// dense grid plus every regime boundary found by bisection with a +-W neighbourhood), applies the collateral payout
// limit itself (round 4, referenceDeliverable), values each executed call itself, and keeps the best by the
// documented rule, written out here (not compareAaveChoices): net desc, then actual repayment asc, then request
// DESC, then debt reserve index asc, then collateral reserve index asc (getReservesList order at the pin).
const BPS = 10_000n;
function mulberry32(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
/** Uniform BigInt in [lo, hi] from a float PRNG (53-bit chunks). */
const randBig = (rnd, lo, hi) => {
  const span = hi - lo + 1n;
  let x = 0n;
  for (let i = 0; i < 4; i++) x = (x << 53n) | BigInt(Math.floor(rnd() * 2 ** 53));
  return lo + (x % span);
};
const pick = (rnd, xs) => xs[Math.floor(rnd() * xs.length)];
/** The pairs the reference may use: open reserves, the user's borrow / collateral bits, bonus > 100 %, Pool flash source on. */
function referencePairs(market, user) {
  const em = user.eMode === 0n ? null : market.eModes.get(Number(user.eMode));
  const debts = [];
  const colls = [];
  market.reserves.forEach((r, i) => {
    if (!r.open) return;
    const { coll, debt } = user.balances[i];
    if (((user.config >> (2n * r.id)) & 1n) === 1n && debt > 0n) debts.push({ r, amount: debt });
    if (((user.config >> (2n * r.id + 1n)) & 1n) === 1n && coll > 0n) colls.push({ r, amount: coll, bonus: em && ((em.bitmap >> r.id) & 1n) === 1n ? em.bonus : r.cfg.liquidationBonus });
  });
  return debts.flatMap((d) => colls.map((c) => ({ d, c }))).filter(({ d, c }) => c.bonus > BPS && d.r.flash.enabled && d.r.flash.capacity > 0n);
}
/**
 * Round 4: the underlying the collateral reserve can pay out, from aave-v3-origin @ aedc9dd4 directly — the burn
 * takes collateralReceived from the virtual balance (LiquidationLogic.sol:474-480 -> ReserveLogic.sol:163-165) and
 * the aToken's underlying (LiquidationLogic.sol:483-491); a flash loan from the same reserve took the repayment out of
 * both first (FlashLoanLogic.sol:180-182) and the repayment is back in the virtual balance only (LL:546-552).
 */
const referenceDeliverable = (d, c, e) => {
  const same = d.r.asset === c.r.asset;
  const virtualAtBurn = c.r.virtualBalance - (same ? e.actualDebtRepaid : 0n) + (same ? e.actualDebtRepaid : 0n);
  const cashAtBurn = c.r.underlyingBalance - (same ? e.actualDebtRepaid : 0n);
  return e.collateralReceived <= virtualAtBurn && e.collateralReceived <= cashAtBurn;
};
/** The documented order, written out independently of compareAaveChoices: true when `a` ranks before `b`. */
const referenceBefore = (a, b) => (a.net !== b.net ? a.net > b.net : a.actual !== b.actual ? a.actual < b.actual : a.request !== b.request ? a.request > b.request
  : a.debtIndex !== b.debtIndex ? a.debtIndex < b.debtIndex : a.collateralIndex < b.collateralIndex);
const pairState = (d, c, account) => ({
  ruleset: AAVE_RULESET_V3_8, totalDebtBase: account.totalDebtBase, hf: account.healthFactor,
  debt: { unit: d.r.unit, price: d.r.price, userDebt: d.amount },
  collateral: { unit: c.r.unit, price: c.r.price, userBalance: c.amount, bonus: c.bonus, protocolFeeBps: c.r.cfg.liquidationProtocolFee },
});
/** The objective, computed here from the executed call: proceeds floor, actual repayment and flash fee ceil. */
function referenceNet(p, e, premium) {
  const proceeds = floorDiv(e.collateralReceived * p.collateral.price, p.collateral.unit);
  const repay = ceilDiv(e.actualDebtRepaid * p.debt.price, p.debt.unit);
  const feeDebt = ceilDiv(e.actualDebtRepaid * premium, BPS);
  return proceeds - repay - ceilDiv(feeDebt * p.debt.price, p.debt.unit);
}
function referenceRequests(p, capacity, { exhaustiveUpTo = 4_000n, W = 3_000n, gridN = 1_024n } = {}, deliverable = () => true) {
  const cap = aaveV38Executed(p, 0n).maxLiquidatableDebt;
  if (cap === 0n) return [];
  if (cap <= exhaustiveUpTo) return Array.from({ length: Number(cap) }, (_, i) => BigInt(i + 1));
  const out = new Set();
  const add = (r) => { if (r >= 1n && r <= cap) out.add(r); };
  const around = (r) => { for (let k = -W; k <= W; k++) add(r + k); };
  for (const r of [1n, cap, capacity, p.debt.userDebt]) around(r);
  for (let k = 0n; k <= gridN; k++) add(1n + ((cap - 1n) * k) / gridN);
  const bal = p.collateral.userBalance;
  const sig = (r) => {
    const e = aaveV38Executed(p, r);
    return `${e.reverts}|${e.collateralReceived + e.protocolFee === bal}|${e.collateralLimited}|${e.actualDebtRepaid <= capacity}|${deliverable(e)}`;
  };
  const flips = (a, b, sa, sb) => {
    if (sa === sb || b - a <= 1n) { if (sa !== sb) around(b); return; }
    const m = (a + b) / 2n;
    const sm = sig(m);
    flips(a, m, sa, sm);
    flips(m, b, sm, sb);
  };
  const pts = [...out].sort((x, y) => (x < y ? -1 : x > y ? 1 : 0));
  for (let i = 1; i < pts.length; i++) flips(pts[i - 1], pts[i], sig(pts[i - 1]), sig(pts[i]));
  return [...out];
}
function referenceBest(market, user, account, opts, extra = null) {
  let best = null;
  let liquidityRejected = false;
  const pairBests = [];
  for (const { d, c } of referencePairs(market, user)) {
    const p = pairState(d, c, account);
    const ok = (e) => referenceDeliverable(d, c, e);
    const rs = referenceRequests(p, d.r.flash.capacity, opts, ok);
    if (extra && extra.debt === d.r.asset && extra.collateral === c.r.asset) rs.push(extra.request);
    let pairBest = null;
    for (const r of rs) {
      const e = aaveV38Executed(p, r);
      if (e.reverts === null && !ok(e)) liquidityRejected = true;
      if (e.reverts !== null || !ok(e) || e.actualDebtRepaid < 1n || e.actualDebtRepaid > d.r.flash.capacity) continue;
      const net = referenceNet(p, e, market.premium);
      if (net < 1n) continue;
      const cand = { debt: d.r.asset, collateral: c.r.asset, net, actual: e.actualDebtRepaid, request: r, debtIndex: d.r.index, collateralIndex: c.r.index };
      if (!pairBest || referenceBefore(cand, pairBest)) pairBest = cand;
    }
    if (pairBest) pairBests.push(pairBest);
    if (pairBest && (!best || referenceBefore(pairBest, best))) best = pairBest;
  }
  // a cross-pair tie: another pair reaches the same (net, actual repayment) — the request / reserve keys decide
  if (best) best.crossPairTie = pairBests.some((b) => b !== best && b.net === best.net && b.actual === best.actual);
  referenceBest.liquidityRejected = liquidityRejected; // did the payout limit reject any otherwise-executable call?
  return best;
}
function referenceBestUnbounded(market, user, account, opts) {
  const reserves = market.reserves.map((r) => ({ ...r, virtualBalance: 10n ** 40n, underlyingBalance: 10n ** 40n }));
  return referenceBest({ ...market, reserves }, user, account, opts);
}
const reserveOf = ({ asset, id, index = Number(id), decimals, price, bonus, lpf = 0n, capacity = 10n ** 30n, flash = true, open = true, virtualBalance = 10n ** 30n, underlyingBalance = 10n ** 30n }) => ({
  asset, id, index, cfg: I.decodeReserveConfiguration(cfgWord({ bonus, decimals, lpf, flash })), price, unit: 10n ** decimals, open, problem: null,
  flash: { enabled: flash, capacity }, virtualBalance, underlyingBalance,
});
/** A seeded random account: 3 reserves (decimals 6/8/18), 1-2 debts, 1-3 collaterals, eMode on/off, every limit regime. */
function randomState(rnd, { realistic }) {
  const dec = () => pick(rnd, [6n, 8n, 18n]);
  // unit value in base units (1e8 = $1): exhaustive states keep a debt unit at $0.5..$20 so the cap is <= ~12,000 units
  const priceFor = (d, role) => {
    if (realistic) return pick(rnd, [E8, 3_000n * E8, 60_000n * E8, 25n * E8 / 10n]) * randBig(rnd, 9_000n, 11_000n) / 10_000n;
    const unitBase = role === "debt" ? randBig(rnd, 5n * 10n ** 7n, 2n * E8 * 10n) : randBig(rnd, 1n, 5n * E8 * 10n);
    return unitBase * 10n ** d;
  };
  const decs = [dec(), dec(), dec()];
  const prices = [priceFor(decs[0], "debt"), priceFor(decs[1], "debt"), priceFor(decs[2], "coll")];
  const reserves = [0, 1, 2].map((i) => reserveOf({
    asset: addr(0xe000 + i), id: BigInt(i), decimals: decs[i], price: prices[i], bonus: randBig(rnd, 10_020n, 11_500n),
    lpf: rnd() < 0.35 ? 0n : randBig(rnd, 1n, 3_000n),
  }));
  const units = (usd, i) => (BigInt(Math.round(usd * 1e6)) * E8 * reserves[i].unit) / (reserves[i].price * 10n ** 6n);
  const span = realistic ? [500, 40_000] : [300, 6_000];
  const usd = () => span[0] + rnd() * (span[1] - span[0]);
  const debtIdx = rnd() < 0.5 ? [0] : [0, 1];
  const collIdx = [1, 2].filter(() => rnd() < 0.8);
  if (collIdx.length === 0) collIdx.push(2);
  if (rnd() < 0.2) collIdx.push(0); // the debt asset is also collateral
  const balances = reserves.map(() => ({ coll: 0n, debt: 0n }));
  let config = 0n;
  let totalDebtBase = 0n;
  for (const i of debtIdx) {
    balances[i].debt = units(usd(), i) + 1n;
    config |= 1n << (2n * BigInt(i));
    totalDebtBase += ceilDiv(balances[i].debt * reserves[i].price, reserves[i].unit);
  }
  for (const i of collIdx) {
    balances[i].coll = units(usd() * (0.05 + rnd() * 1.5), i) + 1n;
    config |= 1n << (2n * BigInt(i) + 1n);
  }
  totalDebtBase += rnd() < 0.3 ? randBig(rnd, 0n, 20_000n * E8) : 0n; // other debt elsewhere
  const eModeOn = rnd() < 0.4;
  const eModes = new Map([[1, { bonus: randBig(rnd, 10_010n, 10_600n), bitmap: randBig(rnd, 0n, 7n) }]]);
  // flash capacity: unlimited, a random share of the debt, or exactly at / next to an executed full-seizure repayment
  for (const i of debtIdx) {
    const mode = rnd();
    const d = balances[i].debt;
    if (mode < 0.3) continue;
    if (mode < 0.65) { reserves[i].flash.capacity = randBig(rnd, 1n, d + d / 5n); continue; }
    const c = pick(rnd, collIdx);
    const bonus = eModeOn && ((eModes.get(1).bitmap >> BigInt(c)) & 1n) === 1n ? eModes.get(1).bonus : reserves[c].cfg.liquidationBonus;
    const full = ceilDiv(floorDiv(reserves[c].price * balances[c].coll * reserves[i].unit, reserves[i].price * reserves[c].unit) * BPS, bonus);
    reserves[i].flash.capacity = full + randBig(rnd, -2n, 2n) > 0n ? full + randBig(rnd, -2n, 2n) : 1n;
  }
  randomPayout(rnd, reserves, balances, collIdx);
  const market = { premium: pick(rnd, [0n, 5n, 5n, 9n, 30n]), wethPrice: 3_000n * E8, eModes, reserves };
  const user = { config, eMode: eModeOn ? 1n : 0n, balances };
  const account = { totalDebtBase, healthFactor: randBig(rnd, 850_000_000_000_000_000n, 999_999_999_999_999_999n) };
  return { market, user, account };
}
/**
 * Round 4: the collateral reserves' pinned payout state — unlimited, or a virtual balance and / or underlying cash
 * anywhere from 0 to just above the collateral (and, for a reserve that is also the debt, to just above collateral +
 * debt: the same-reserve flash loan takes the repayment out of the cash first).
 */
function randomPayout(rnd, reserves, balances, collIdx) {
  for (const i of collIdx) {
    const mode = rnd();
    if (mode < 0.45) continue;
    const top = balances[i].coll + balances[i].debt;
    const near = () => (rnd() < 0.15 ? 0n : randBig(rnd, 0n, top + top / 5n));
    if (mode < 0.65) reserves[i].virtualBalance = near();
    else if (mode < 0.85) reserves[i].underlyingBalance = near();
    else [reserves[i].virtualBalance, reserves[i].underlyingBalance] = [near(), near()];
  }
}
/**
 * Codex round 3's tie family: 2 debt reserves with the SAME unit and price (different debts) and 1-2 collateral
 * reserves, the second a clone of the first's unit, price, bonus and fee (equal or different balances); 100 % or 50 %
 * close factor; a full seizure often repays the same amount from either debt -> ties on (net, actual repayment) that
 * only the request (and then the reserve order) can break.
 */
function tieState(rnd) {
  const dDec = pick(rnd, [6n, 8n, 18n]);
  const cDec = pick(rnd, [6n, 8n, 18n]);
  const dPrice = randBig(rnd, 5n * 10n ** 7n, 2n * E8 * 10n) * 10n ** dDec;
  const cPrice = randBig(rnd, 1n, 5n * E8 * 10n) * 10n ** cDec;
  const bonus = randBig(rnd, 10_020n, 11_500n);
  const lpf = rnd() < 0.5 ? 0n : randBig(rnd, 1n, 3_000n);
  const twinColl = rnd() < 0.5;
  const reserves = [
    reserveOf({ asset: addr(0xf000), id: 0n, decimals: dDec, price: dPrice, bonus: 10_500n }),
    reserveOf({ asset: addr(0xf001), id: 1n, decimals: dDec, price: dPrice, bonus: 10_500n }),
    reserveOf({ asset: addr(0xf002), id: 2n, decimals: cDec, price: cPrice, bonus, lpf }),
    ...(twinColl ? [reserveOf({ asset: addr(0xf003), id: 3n, decimals: cDec, price: cPrice, bonus, lpf })] : []),
  ];
  const units = (usd, i) => (BigInt(Math.round(usd * 1e6)) * E8 * reserves[i].unit) / (reserves[i].price * 10n ** 6n);
  const balances = reserves.map(() => ({ coll: 0n, debt: 0n }));
  balances[0].debt = units(300 + rnd() * 5_700, 0) + 1n;
  balances[1].debt = rnd() < 0.2 ? balances[0].debt : units(300 + rnd() * 5_700, 1) + 1n;
  balances[2].coll = units(150 + rnd() * 3_000, 2) + 1n;
  if (twinColl) balances[3].coll = rnd() < 0.5 ? balances[2].coll : units(150 + rnd() * 3_000, 3) + 1n;
  let config = (1n << 0n) | (1n << 2n) | (1n << 5n);
  if (twinColl) config |= 1n << 7n;
  const totalDebtBase = [0, 1].reduce((t, i) => t + ceilDiv(balances[i].debt * dPrice, reserves[i].unit), 0n);
  if (rnd() < 0.3) {
    const cap = randBig(rnd, 1n, balances[0].debt);
    reserves[0].flash.capacity = cap;
    reserves[1].flash.capacity = cap;
  }
  randomPayout(rnd, reserves, balances, twinColl ? [2, 3] : [2]);
  const market = { premium: pick(rnd, [0n, 5n, 9n]), wethPrice: 3_000n * E8, eModes: new Map(), reserves };
  const account = { totalDebtBase, healthFactor: randBig(rnd, 850_000_000_000_000_000n, 999_999_999_999_999_999n) };
  return { market, user: { config, eMode: 0n, balances }, account };
}
/** The same state with market.reserves (and the user's balances with them) iterated in another order. */
function shuffled(state, rnd) {
  const n = state.market.reserves.length;
  const perm = Array.from({ length: n }, (_, i) => i);
  for (let i = n - 1; i > 0; i--) {
    const j = Math.floor(rnd() * (i + 1));
    [perm[i], perm[j]] = [perm[j], perm[i]];
  }
  return {
    market: { ...state.market, reserves: perm.map((i) => state.market.reserves[i]) },
    user: { ...state.user, balances: perm.map((i) => state.user.balances[i]) },
    account: state.account,
  };
}
const gridMisses = { n: 0 };
/** Chooser vs reference on one state: same pair, same net, same actual repayment; the request replays exactly. */
function checkAgainstReference(state, tag, opts, stats = null) {
  const ref = referenceBest(state.market, state.user, state.account, opts);
  if (stats && ref?.crossPairTie) stats.ties = (stats.ties ?? 0) + 1;
  if (stats && referenceBest.liquidityRejected) {
    const free = referenceBestUnbounded(state.market, state.user, state.account, opts);
    const key = (b) => (b ? `${b.debt}|${b.collateral}|${b.request}` : "none");
    if (key(free) !== key(ref)) stats.liquidityBound = (stats.liquidityBound ?? 0) + 1; // the payout limit changed the answer
  }
  let got;
  try {
    got = I.selectAaveV3Pair(state);
  } catch (e) {
    assert.equal(ref, null, `${tag}: chooser refused (${e.code}) but the reference found ${ref?.net}`);
    return "refused";
  }
  assert.ok(ref, `${tag}: chooser found net ${got.netBase} but the reference found nothing`);
  if (!opts?.exhaustiveUpTo && got.netBase > ref.net) {
    // a grid can miss the best request of a wide window (18-decimal debt): the chooser must then be the reference's
    // best once its one (pair, request) is added to the grid — no grid point of any pair beats or ties it
    const withIt = referenceBest(state.market, state.user, state.account, opts, { debt: got.debt.r.asset, collateral: got.collateral.r.asset, request: got.debtToCover });
    assert.deepEqual([withIt.debt, withIt.collateral, withIt.net, withIt.request], [got.debt.r.asset, got.collateral.r.asset, got.netBase, got.debtToCover], tag);
    gridMisses.n += 1;
  } else {
    assert.deepEqual([got.debt.r.asset, got.collateral.r.asset, got.netBase], [ref.debt, ref.collateral, ref.net], tag);
  }
  // exhaustive reference: the same actual repayment; grid reference: the chooser's is never larger (the tie rule
  // wants the smallest, and a grid may not hold a level's first request)
  if (opts?.exhaustiveUpTo) assert.deepEqual([got.actualDebtRepaid, got.debtToCover], [ref.actual, ref.request], tag);
  else if (got.netBase === ref.net) assert.ok(got.actualDebtRepaid <= ref.actual, `${tag}: actual ${got.actualDebtRepaid} > reference ${ref.actual}`);
  const p = pairState(got.debt, got.collateral, state.account);
  const e = aaveV38Executed(p, got.debtToCover);
  assert.equal(e.reverts, null, tag);
  assert.ok(referenceDeliverable(got.debt, got.collateral, e), `${tag}: the collateral reserve cannot pay out ${e.collateralReceived}`);
  assert.equal(e.actualDebtRepaid, got.actualDebtRepaid, tag);
  assert.ok(e.actualDebtRepaid <= got.debt.r.flash.capacity, tag);
  assert.equal(referenceNet(p, e, state.market.premium), got.netBase, tag);
  return e.collateralLimited ? "collateral-limited" : got.debtToCover === e.maxLiquidatableDebt ? "at-cap" : "prefix";
}

describe("W69 Aave v3 sizing round 3 (Codex REQUEST_CHANGES at 5c436263): flash capacity bounds the ACTUAL repayment, exact pair ranking", () => {
  // Codex's case: $5,000 USDC debt; 1.55 WETH ($3,000, 5 % bonus) and 0.02 WBTC ($60,000, 10 % bonus); fees 0; premium 5
  const CODEX = addr(0x1006);
  const codexChain = (capacity) => {
    const st = chain();
    st.reserves[0].cfg = { bonus: 10_500n, decimals: 18n, lpf: 0n };
    st.reserves[2].cfg = { bonus: 11_000n, decimals: 8n, lpf: 0n };
    st.reserves[1].virtual = capacity;
    st.users.set(CODEX, user(ucfg({ coll: [0n, 2n], debt: [1n] }), 0n, { [WETH]: 155n * 10n ** 16n, [WBTC]: 2_000_000n }, { [USDC]: 5_000n * 10n ** 6n }, 5_000n * E8));
    return st;
  };
  const wbtcP = { ruleset: AAVE_RULESET_V3_8, totalDebtBase: 5_000n * E8, hf: HF, debt: { unit: 10n ** 6n, price: E8, userDebt: 5_000n * 10n ** 6n }, collateral: { unit: 10n ** 8n, price: 60_000n * E8, userBalance: 2_000_000n, bonus: 11_000n, protocolFeeBps: 0n } };
  const planInput = (capacity) => ({
    ruleset: AAVE_RULESET_V3_8, totalDebtBase: 5_000n * E8, healthFactorE18: HF,
    debt: { decimals: 6n, priceBase: E8, userDebt: 5_000n * 10n ** 6n },
    collateral: { decimals: 8n, priceBase: 60_000n * E8, userBalance: 2_000_000n, liquidationBonusBps: 11_000n, protocolFeeBps: 0n },
    lenders: [{ id: "AAVE_V3", capacity }],
    pools: [{ kind: "V2", id: "MARK", reserveIn: 10n ** 8n * E8 * 10n ** 30n, reserveOut: 10n ** 6n * 60_000n * E8 * 10n ** 30n, feeBps: 0n }],
    debtUnitsPerEth: 3_000n * 10n ** 6n, gasUnits: 1n, gasPriceWei: 0n, gasCostDebt: 0n,
  });

  it("aaveV38Executed: a request above the capacity seizes the whole WBTC balance and Aave pulls exactly 1,090,909,091 (LiquidationLogic.sol:605-608); at 1,090,909,091 it leaves 1 sat and reverts", () => {
    const above = aaveV38Executed(wbtcP, 1_090_909_800n);
    assert.deepEqual([above.reverts, above.collateralLimited, above.collateralReceived, above.actualDebtRepaid, above.maxLiquidatableDebt], [null, true, 2_000_000n, 1_090_909_091n, 5_000n * 10n ** 6n]);
    const at = aaveV38Executed(wbtcP, 1_090_909_091n);
    assert.deepEqual([at.reverts, at.collateralReceived, at.actualDebtRepaid], ["MUST_NOT_LEAVE_DUST", 1_999_999n, 1_090_909_091n]);
    assert.deepEqual(aaveV38Executed(wbtcP, 10n ** 30n), above, "requests above the cap are clamped to it (LiquidationLogic.sol:280-282)");
    assert.equal(aaveV38Executed({ ...wbtcP, hf: 10n ** 18n }, 1n).reverts, "HEALTH_FACTOR_NOT_BELOW_THRESHOLD");
  });

  it("Codex's case: at capacity 1,090,909,091 the chooser records WBTC (net 108,545,452 USDC units at the oracle mark), the flash loan is the ACTUAL repayment, the call amount is kept apart; one unit less records WETH", async () => {
    let st = codexChain(1_090_909_091n);
    let { by } = await size(st, [node(st), node(st)], [CODEX]);
    let r = by[CODEX];
    assert.equal(r.status, "SIZED", r.error);
    assert.deepEqual([r.debtAsset, r.collateralAsset], [USDC, WBTC]);
    assert.deepEqual([r.pairActualDebtRepaid, r.pairDebtToCover], [1_090_909_091n, 5_000n * 10n ** 6n]);
    assert.deepEqual([r.plan.borrowAmount, r.plan.debtToCover, r.plan.collateralSeized, r.plan.flashFee], [1_090_909_091n, 5_000n * 10n ** 6n, 2_000_000n, 545_455n]);
    // $1,200 of WBTC at the oracle mark - 1,090,909,091 - 545,455 flash fee (the ORACLE_MARK pool floors 1 unit)
    assert.equal(r.plan.netProfitDebt + r.plan.gasCostDebt, 108_545_453n);
    assert.equal(r.pairNetBase, 10_854_545_400n);
    st = codexChain(1_090_909_090n); // control: WBTC's full seizure needs 1,090,909,091
    ({ by } = await size(st, [node(st), node(st)], [CODEX]));
    r = by[CODEX];
    assert.equal(r.status, "SIZED", r.error);
    assert.equal(r.collateralAsset, WETH);
    assert.ok(r.plan.borrowAmount <= 1_090_909_090n);
  });

  it("the planner (AAVE_V3_8) searches requests up to the close-factor cap and bounds the PULLED amount by the lender capacity; replay matches", () => {
    const res = sizeEvmFlashloanLiquidation(planInput(1_090_909_091n));
    assert.equal(res.profitable, true, res.reason);
    assert.deepEqual([res.plan.borrowAmount, res.plan.debtToCover, res.plan.collateralSeized], [1_090_909_091n, 5_000n * 10n ** 6n, 2_000_000n]);
    // the repayment is NOT monotone in the request: from 1,090,909,200 the whole balance is seized at the request
    // (maxCollateral == balance, LiquidationLogic.sol:609-612), from 1,090,909,800 the balance binds and it drops back
    const s = aaveV38StructuralRequests(wbtcP, 1_090_909_091n);
    assert.equal(s.fullSeizureFrom, 1_090_909_200n);
    assert.ok(s.requests.includes(5_000n * 10n ** 6n));
    const pulled = [1_090_909_200n, 1_090_909_799n, 1_090_909_800n].map((r) => aaveV38Executed(wbtcP, r).actualDebtRepaid);
    assert.deepEqual(pulled, [1_090_909_200n, 1_090_909_799n, 1_090_909_091n]);
    // the legacy V3.3 path keeps its own search (capacity-bounded request, unchanged)
    const legacy = sizeEvmFlashloanLiquidation({ ...planInput(1_090_909_091n), ruleset: undefined });
    assert.ok(legacy.plan === null || legacy.plan.debtToCover <= 1_090_909_091n);
  });

  it("property: 2,000 seeded random account states (decimals 6/8/18, eMode on/off, collateral-, dust-, capacity- and (round 4) payout-limited) — chooser == exhaustive brute force over every request", () => {
    const rnd = mulberry32(0x5c436263);
    const seen = new Map();
    const stats = {};
    for (let k = 0; k < 2_000; k++) {
      const kind = checkAgainstReference(randomState(rnd, { realistic: false }), `exhaustive state ${k}`, { exhaustiveUpTo: 10n ** 9n }, stats);
      seen.set(kind, (seen.get(kind) ?? 0) + 1);
    }
    for (const kind of ["refused", "collateral-limited", "at-cap", "prefix"]) assert.ok((seen.get(kind) ?? 0) >= 20, `${kind}: ${seen.get(kind)}`);
    assert.ok((stats.liquidityBound ?? 0) >= 100, `the collateral payout limit changed the answer in only ${stats.liquidityBound} states`);
  });

  it("property: 300 seeded realistic states ($1 / $2.5 / $3,000 / $60,000 assets, $500-$40,000 positions) — chooser >= dense-grid + boundary brute force, and == it once its point is on the grid", () => {
    const rnd = mulberry32(0x832);
    for (let k = 0; k < 300; k++) checkAgainstReference(randomState(rnd, { realistic: true }), `realistic state ${k}`, { W: 400n, gridN: 512n });
    assert.ok(gridMisses.n < 150, `the grid reference missed the chooser's optimum in ${gridMisses.n} of 300 states`);
  });

  it("ties: equal nets go to the smaller actual repayment, then (same request) the earlier debt / collateral reserve", () => {
    const twin = (asset, id) => reserveOf({ asset, id, decimals: 8n, price: 60_000n * E8, bonus: 11_000n });
    const market = { premium: 5n, wethPrice: 3_000n * E8, eModes: new Map(), reserves: [reserveOf({ asset: USDC, id: 0n, decimals: 6n, price: E8, bonus: 10_500n }), twin(addr(0xb1), 1n), twin(addr(0xb2), 2n)] };
    const u = { config: ucfg({ coll: [1n, 2n], debt: [0n] }), eMode: 0n, balances: [{ coll: 0n, debt: 5_000n * 10n ** 6n }, { coll: 2_000_000n, debt: 0n }, { coll: 2_000_000n, debt: 0n }] };
    const got = I.selectAaveV3Pair({ market, user: u, account: { totalDebtBase: 5_000n * E8, healthFactor: HF } });
    assert.equal(got.collateral.r.asset, addr(0xb1));
    assert.equal(referenceBest(market, u, { totalDebtBase: 5_000n * E8, healthFactor: HF }).collateral, addr(0xb1));
  });
});

// =====================================================================================================================
describe("W69 Aave v3 sizing round 4 (Codex REQUEST_CHANGES at a911bd66): one total tie order, collateral the reserve can pay out", () => {
  const CODEX = addr(0x1006);
  const TIE = addr(0x1007);
  const USDT = addr(0xdac1);
  const codexChain = (capacity) => {
    const st = chain();
    st.reserves[0].cfg = { bonus: 10_500n, decimals: 18n, lpf: 0n };
    st.reserves[2].cfg = { bonus: 11_000n, decimals: 8n, lpf: 0n };
    st.reserves[1].virtual = capacity;
    st.users.set(CODEX, user(ucfg({ coll: [0n, 2n], debt: [1n] }), 0n, { [WETH]: 155n * 10n ** 16n, [WBTC]: 2_000_000n }, { [USDC]: 5_000n * 10n ** 6n }, 5_000n * E8));
    return st;
  };
  // Codex's tie: two $1 six-decimal debts in reserve order ($2,000 USDC, then $3,000 USDT), 0.5 WETH at $2,200, 10 %
  // bonus, no protocol fee, premium 5: either pair seizes all the WETH and pulls 1,000,000,000 for a net of 9,950,000,000
  const tieChain = () => {
    const st = chain();
    st.reserves[0].cfg = { bonus: 11_000n, decimals: 18n, lpf: 0n };
    st.reserves[0].price = 2_200n * E8;
    st.reserves.push({ asset: USDT, id: 3n, aToken: addr(0xa3), vDebt: addr(0xd3), cfg: { bonus: 10_450n, decimals: 6n }, tokenDecimals: 6n, price: E8, grace: 0n, virtual: 10n ** 12n });
    st.users.set(TIE, user(ucfg({ coll: [0n], debt: [1n, 3n] }), 0n, { [WETH]: 5n * 10n ** 17n }, { [USDC]: 2_000n * 10n ** 6n, [USDT]: 3_000n * 10n ** 6n }, 5_000n * E8));
    return st;
  };

  it("compareAaveChoices is a total order over (net desc, actual repayment asc, request DESC, debt index asc, collateral index asc)", () => {
    const c = (net, actualDebtRepaid, request, debtIndex, collateralIndex) => ({ net, actualDebtRepaid, request, debtIndex, collateralIndex });
    const chain5 = [c(10n, 5n, 9n, 0, 0), c(9n, 1n, 99n, 0, 0), c(9n, 2n, 99n, 0, 0), c(9n, 2n, 50n, 0, 0), c(9n, 2n, 50n, 1, 0), c(9n, 2n, 50n, 1, 2)];
    for (let i = 0; i < chain5.length; i++) {
      for (let j = 0; j < chain5.length; j++) assert.ok(Math.sign(I.compareAaveChoices(chain5[i], chain5[j])) === Math.sign(i - j), `${i} vs ${j}`);
    }
    const rnd = mulberry32(0xa911);
    const draw = () => c(BigInt(Math.floor(rnd() * 3)), BigInt(Math.floor(rnd() * 3)), BigInt(Math.floor(rnd() * 3)), Math.floor(rnd() * 2), Math.floor(rnd() * 2));
    for (let k = 0; k < 5_000; k++) {
      const [a, b, x] = [draw(), draw(), draw()];
      assert.ok(Math.sign(I.compareAaveChoices(a, b)) === -Math.sign(I.compareAaveChoices(b, a)), "antisymmetric");
      assert.equal(I.compareAaveChoices(a, b) === 0, JSON.stringify(a, (_k, v) => (typeof v === "bigint" ? `${v}` : v)) === JSON.stringify(b, (_k, v) => (typeof v === "bigint" ? `${v}` : v)), "0 only for equal keys");
      if (I.compareAaveChoices(a, b) <= 0 && I.compareAaveChoices(b, x) <= 0) assert.ok(I.compareAaveChoices(a, x) <= 0, "transitive");
    }
  });

  it("Codex's tie: equal net and equal actual repayment -> the LARGER request (USDT, 3,000,000,000) wins over the earlier reserve (USDC, 2,000,000,000)", async () => {
    const st = tieChain();
    const { by } = await size(st, [node(st), node(st)], [TIE]);
    const r = by[TIE];
    assert.equal(r.status, "SIZED", r.error);
    assert.deepEqual([r.debtAsset, r.collateralAsset, r.pairDebtToCover, r.pairActualDebtRepaid, r.pairNetBase], [USDT, WETH, 3_000n * 10n ** 6n, 10n ** 9n, 9_950_000_000n]);
    // each pair alone: the same net and repayment, its own reserve debt as the request (100 % close factor: $1,100 collateral)
    st.users.get(TIE).debt = { [USDC]: 2_000n * 10n ** 6n };
    st.users.get(TIE).config = ucfg({ coll: [0n], debt: [1n] });
    const alone = (await size(st, [node(st), node(st)], [TIE])).by[TIE];
    assert.deepEqual([alone.debtAsset, alone.pairDebtToCover, alone.pairActualDebtRepaid, alone.pairNetBase], [USDC, 2_000n * 10n ** 6n, 10n ** 9n, 9_950_000_000n]);
  });

  it("Codex's payout case: WBTC's virtual balance 0 at the pin -> WBTC (2,000,000 sats) is not executable; the chooser records WETH", async () => {
    let st = codexChain(1_090_909_091n);
    st.reserves[2].virtual = 0n;
    let r = (await size(st, [node(st), node(st)], [CODEX])).by[CODEX];
    assert.equal(r.status, "SIZED", r.error);
    assert.equal(r.collateralAsset, WETH);
    // the aToken's underlying cash binds the same way (virtual ample, 1 sat short of the full seizure)
    st = codexChain(1_090_909_091n);
    st.reserves[2].cash = 1_999_999n;
    r = (await size(st, [node(st), node(st)], [CODEX])).by[CODEX];
    assert.deepEqual([r.status, r.collateralAsset], ["SIZED", WETH]);
    st = codexChain(1_090_909_091n);
    st.reserves[2].cash = 2_000_000n; // exactly enough: unchanged from round 3
    r = (await size(st, [node(st), node(st)], [CODEX])).by[CODEX];
    assert.deepEqual([r.status, r.collateralAsset, r.plan.collateralSeized], ["SIZED", WBTC, 2_000_000n]);
  });

  it("a smaller executable request when the payout binds (WETH paused): WBTC sized to at most the 300,000 sats the reserve holds; none at all -> COLLATERAL_LIQUIDITY_SHORT", async () => {
    let st = codexChain(10n ** 12n);
    st.reserves[0].cfg.paused = true;
    st.reserves[2].virtual = 300_000n;
    let r = (await size(st, [node(st), node(st)], [CODEX])).by[CODEX];
    assert.equal(r.status, "SIZED", r.error);
    assert.equal(r.collateralAsset, WBTC);
    const p = { ruleset: AAVE_RULESET_V3_8, totalDebtBase: 5_000n * E8, hf: HF, debt: { unit: 10n ** 6n, price: E8, userDebt: 5_000n * 10n ** 6n },
      collateral: { unit: 10n ** 8n, price: 60_000n * E8, userBalance: 2_000_000n, bonus: 11_000n, protocolFeeBps: 0n, liquidity: { virtualBalance: 300_000n, underlyingBalance: 10n ** 30n, sameReserve: false } } };
    // requests up to 163,637,399 (300,000 sats) execute, 163,637,400 (300,001 sats) reverts: the reserve's payout bound
    assert.deepEqual([aaveV38Executed(p, 163_637_399n).collateralReceived, aaveV38Executed(p, 163_637_399n).reverts, aaveV38Executed(p, 163_637_400n).reverts], [300_000n, null, "COLLATERAL_LIQUIDITY_SHORT"]);
    // the record: request 163,632,000 -> 299,992 sats (base 272,720 * 110 % has no floor loss), net 1,628,138,400 —
    // 300 base units above the smallest 300,000-sat request (163,636,800: 0.8 sat floored, 1 more flash-fee unit)
    assert.deepEqual([r.pairDebtToCover, r.pairActualDebtRepaid, r.plan.collateralSeized, r.pairNetBase], [163_632_000n, 163_632_000n, 299_992n, 1_628_138_400n]);
    assert.equal(I.aaveV38OracleNet(p, aaveV38Executed(p, 163_636_800n), 5n).netBase, 1_628_138_100n);
    assert.equal(aaveV38Executed(p, r.pairDebtToCover).reverts, null);
    assert.equal(aaveV38Executed(p, 5_000n * 10n ** 6n).reverts, "COLLATERAL_LIQUIDITY_SHORT", "the full seizure (2,000,000 sats) is not executable");
    st.reserves[2].virtual = 0n;
    r = (await size(st, [node(st), node(st)], [CODEX])).by[CODEX];
    assert.equal(r.status, "COLLATERAL_LIQUIDITY_SHORT");
  });

  it("aaveV38Executed step 6: distinct reserves need C <= virtual and C <= cash; the same reserve (flash-borrowed from it) needs C <= virtual and C + A <= cash", () => {
    const base = { ruleset: AAVE_RULESET_V3_8, totalDebtBase: 3_000n * E8, hf: 900_000_000_000_000_000n, debt: { unit: 10n ** 6n, price: E8, userDebt: 3_000n * 10n ** 6n } };
    const coll = (liquidity) => ({ unit: 10n ** 6n, price: E8, userBalance: 5_000n * 10n ** 6n, bonus: 10_500n, protocolFeeBps: 0n, liquidity });
    const free = aaveV38Executed({ ...base, collateral: coll(undefined) }, 1_000n * 10n ** 6n);
    const [C, A] = [free.collateralReceived, free.actualDebtRepaid];
    assert.deepEqual([C, A, free.reverts], [1_050n * 10n ** 6n, 1_000n * 10n ** 6n, null]);
    const at = (virtualBalance, underlyingBalance, sameReserve) => aaveV38Executed({ ...base, collateral: coll({ virtualBalance, underlyingBalance, sameReserve }) }, A).reverts;
    assert.deepEqual([at(C, C, false), at(C - 1n, C, false), at(C, C - 1n, false)], [null, "COLLATERAL_LIQUIDITY_SHORT", "COLLATERAL_LIQUIDITY_SHORT"]);
    assert.deepEqual([at(C, C + A, true), at(C, C + A - 1n, true), at(C - 1n, 10n ** 30n, true)], [null, "COLLATERAL_LIQUIDITY_SHORT", "COLLATERAL_LIQUIDITY_SHORT"]);
    // the dust rule is checked first (LL order): a dust revert keeps its own name
    assert.equal(aaveV38Executed({ ...base, collateral: coll({ virtualBalance: 0n, underlyingBalance: 0n, sameReserve: false }) }, 2_500n * 10n ** 6n).reverts, "MUST_NOT_LEAVE_DUST");
    assert.throws(() => sizeEvmFlashloanLiquidation({
      totalDebtBase: 1n, healthFactorE18: HF, debt: { decimals: 6n, priceBase: E8, userDebt: 1n },
      collateral: { decimals: 6n, priceBase: E8, userBalance: 1n, liquidationBonusBps: 10_500n, liquidity: { virtualBalance: 1n, underlyingBalance: 1n, sameReserve: false } },
      lenders: [{ id: "X", capacity: 1n }], pools: [], debtUnitsPerEth: 1n, gasUnits: 1n, gasPriceWei: 0n,
    }), /INVALID_INPUT/, "the payout state is an AAVE_V3_8 input");
  });

  it("property: 600 seeded tie-family states (Codex's construction) — chooser == exhaustive brute force including the request and reserve-order keys", () => {
    const rnd = mulberry32(0xa911bd66);
    const stats = {};
    for (let k = 0; k < 600; k++) checkAgainstReference(tieState(rnd), `tie state ${k}`, { exhaustiveUpTo: 10n ** 9n }, stats);
    assert.ok((stats.ties ?? 0) >= 50, `only ${stats.ties} of 600 states had a cross-pair tie on (net, actual repayment)`);
  });

  it("property: 3,000 seeded states, each sized in 3 reserve orders — the choice does not depend on the order reserves / pairs are iterated in", () => {
    const rnd = mulberry32(0x832a4);
    const outcome = (state) => {
      try {
        const g = I.selectAaveV3Pair(state);
        return [g.debt.r.asset, g.collateral.r.asset, g.debtToCover, g.actualDebtRepaid, g.netBase].join("|");
      } catch (e) {
        return `refused ${e.code}`;
      }
    };
    let ties = 0;
    for (let k = 0; k < 3_000; k++) {
      const state = k % 2 === 0 ? tieState(rnd) : randomState(rnd, { realistic: k % 4 === 1 });
      const want = outcome(state);
      for (let t = 0; t < 2; t++) assert.equal(outcome(shuffled(state, rnd)), want, `state ${k} order ${t}`);
      if (k % 2 === 0 && referenceBest(state.market, state.user, state.account, { exhaustiveUpTo: 10n ** 9n })?.crossPairTie) ties += 1;
    }
    assert.ok(ties >= 100, `only ${ties} tie states`);
  });
});

describe("W69 Aave v3 sizing: disarmed runner", () => {
  const tmp = [];
  after(() => tmp.forEach((d) => fs.rmSync(d, { recursive: true, force: true })));
  it("main --once with KEEPER_LIVE_ARMED=0: the candidate carries its sizing in keeper_status.json; only reads, nothing signs or sends", async () => {
    const st = chain();
    const nodes = [node(st), node(st)];
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-aave-size-"));
    tmp.push(dir);
    const env = {
      KEEPER_LIVE_ARMED: "0", KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_CASCADE_LIVE_PLANS: "1",
      KEEPER_AAVE_V3_DISCOVERY: "1", KEEPER_AAVE_V3_CHAINS: "1", KEEPER_AAVE_V3_INDEX_EVERY_S: "1", KEEPER_AAVE_V3_RPC_URLS_1: HOSTS.join(","),
    };
    const deps = { stdout: { write: () => true }, stderr: { write: () => true }, now: () => NOW_MS, aaveV3RpcFactory: () => rpcOver(nodes) };
    assert.equal(await main(["--once", "--state-dir", dir], env, deps), 0); // cycle 1 + its index run
    assert.equal(await main(["--once", "--state-dir", dir], env, deps), 0);
    const doc = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    assert.equal(doc.liveBroadcastCapable, false);
    assert.equal(doc.broadcastedCount, 0);
    assert.equal("liveExecution" in doc, false);
    assert.equal(doc.cascadeOverdrive, undefined);
    const c = doc.aaveV3Discovery.chains[0];
    assert.equal(c.status, "OK", c.error);
    const liq = c.candidates.find((x) => x.borrower === LIQ);
    assert.equal(liq.sizing.status, "SIZED", liq.sizing.error);
    assert.ok(BigInt(liq.sizing.plan.debtToCover) > 14_000n * 10n ** 6n - 100n && BigInt(liq.sizing.maxLiquidatableDebt) === 14_000n * 10n ** 6n);
    assert.equal(liq.sizing.plan.swapLeg.model, "ORACLE_MARK");
    assert.equal(c.timing.sizingRounds, 3);
    const methods = new Set(nodes.flatMap((n) => n.methods));
    assert.deepEqual([...methods].filter((m) => SEND_METHODS.test(m)), []);
    for (const m of methods) assert.ok(["eth_chainId", "eth_blockNumber", "eth_getBlockByNumber", "eth_call", "eth_getLogs"].includes(m), m);
  });
});

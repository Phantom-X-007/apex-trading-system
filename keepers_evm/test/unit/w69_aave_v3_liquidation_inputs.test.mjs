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
import { AAVE_RULESET_V3_8, aaveCloseFactor, aaveLiquidationOutcome } from "../../flashloan_cascade_planner.mjs";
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
    assert.equal(r.pairBonusBase, grossAt(pWbtc, cap, 60_000n * E8, 10n ** 8n));
    assert.equal(r.pairBonusBase, 19_999_940_000n); // $199.9994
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

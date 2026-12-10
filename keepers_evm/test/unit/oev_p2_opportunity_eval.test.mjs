// OEV P2 (lane-b): Chainlink SVR oracle-update opportunity evaluator for Aave v3. Offline mocks only (oev_eval_fixture):
// the DualAggregator's views are decoded from its storage, so the state override the module writes is what moves the
// price; getUserAccountData is the fixture's own v3.8 formula. Read-only and disarmed: nothing is signed or sent.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, it } from "node:test";

import * as O from "../../oev_opportunity_eval.mjs";
import * as E from "../../executor_v3_encoder.mjs";
import { keeperCascadeSettings } from "../../keeper_runner.mjs";
import { debtUnitsToWei } from "../../flashloan_cascade_planner.mjs";
import { READ_ONLY_METHODS, keccak256 } from "../../../evm_hidden_edges_bot/rpc_and_safety.mjs";
import {
  BASE_FEE, D1, E6, E8, ETH_AGG, EXEC, FLASH_STEPS_ARGS, HEAD, NOW_S, OBS0, ROUND0, SP, USDC, V1, WAD, WETH, WSTETH,
  accountOf, addr, forwardFor, forwardOf, hotWord, liquidatedBorrowers, oevChain, oevNode, quorumOf, transSlot, transWord, trigger,
} from "./oev_eval_fixture.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SETTINGS = keeperCascadeSettings({});
const [B1, B2, B3] = [addr(0xb1), addr(0xb2), addr(0xb3)];
const ethUser = (weth, usdc) => ({ coll: { [WETH]: weth }, debt: { [USDC]: usdc } });
const pricesAt = (a) => ({ [WETH]: a, [USDC]: E8, [WSTETH]: (a * 12n) / 10n });

async function evaluate(st, { nodes = [oevNode(st), oevNode(st)], trig = trigger(2_850n * E8), fwd = forwardOf(trig), executor = EXEC, borrowers = Object.keys(st.users), settings = SETTINGS, ev = null, quorum = null } = {}) {
  const q = quorum ?? await quorumOf(nodes);
  ev ??= O.createOevOpportunityEvaluator({ executors: new Map([[1, executor]]), settings });
  const out = await ev({ trigger: trig, forwardData: fwd, quorum: q, deployment: D1, borrowers });
  return { out, nodes, by: (b) => out.borrowers.find((x) => x.borrower === b) };
}
/** Three borrowers that a 5% ETH drop (3000 -> 2850) makes liquidatable; B3 through the derived (capped) wstETH price. */
function threeBorrowers(extra = {}) {
  const st = oevChain({ users: { [B1]: ethUser(10n * WAD, 24_000n * E6), [B2]: ethUser(8n * WAD, 19_500n * E6), [B3]: { coll: { [WSTETH]: 5n * WAD }, debt: { [USDC]: 14_000n * E6 } } }, extra });
  st.profit = { [B1]: 300n * E6, [B2]: 250n * E6, [B3]: 200n * E6 };
  return st;
}

describe("OEV P2 pure core: trigger, DualAggregator override, exact v3.8 HF", () => {
  it("validateSvrTrigger accepts the decodeSvrHint shape; refuses bad shapes (TRIGGER_INVALID) and unpinned aggregators (FEED_UNMAPPED)", () => {
    const t = O.validateSvrTrigger(trigger(2_850n * E8));
    assert.deepEqual([t.answer, t.observationsTimestamp, t.block, t.maxBlock, t.feed.secondaryProxy], [2_850n * E8, OBS0 + 50n, HEAD + 1n, HEAD + 4n, SP]);
    for (const bad of [{ answer: "-1" }, { answer: "0" }, { answer: "1e9" }, { blockTarget: null }, { kind: "other" }, { aggregator: ETH_AGG.toUpperCase() },
      { stateBlock: Number(HEAD) + 1 }, { observationsTimestamp: 2 ** 32 }, { blockTarget: { block: Number(HEAD) + 4, maxBlock: Number(HEAD) + 1 } }]) {
      assert.throws(() => O.validateSvrTrigger(trigger(2_850n * E8, bad)), { code: "TRIGGER_INVALID" }, JSON.stringify(bad));
    }
    // eth-usd-shared-svr is an SVR feed (P1 table) but not one an Aave v3 reserve reads; chain 8453 has no SVR-ETH mapping
    assert.throws(() => O.validateSvrTrigger(trigger(1n, { aggregator: "0xad88fc1a810379ef4efbf2d97ede57e306178e5a" })), { code: "FEED_UNMAPPED" });
    assert.throws(() => O.validateSvrTrigger(trigger(1n, { chainId: 8453 })), { code: "FEED_UNMAPPED" });
  });
  it("dualAggregatorOverride writes round L+1 as _report would: hot vars (both round ids, isLatestSecondary) and the transmission slot", () => {
    const hot = hotWord({ agg: 41n, sec: 39n, latestSecondary: false });
    const accepted = { accepted: true, epochAndRound: 0x1234n, round: 42n, answer: -5n, observationsTimestamp: 77n };
    const { round, stateOverride } = O.dualAggregatorOverride({ aggregator: ETH_AGG, hotVars: hot, accepted, recordedTimestamp: NOW_S });
    assert.equal(round, 42n);
    const diff = stateOverride[ETH_AGG].stateDiff;
    assert.deepEqual(Object.keys(diff).map(BigInt), [13n, transSlot(42n)], "slot 13 and keccak256(uint32 round . 17)");
    assert.equal(BigInt(diff[`0x${(13n).toString(16).padStart(64, "0")}`]), hotWord({ agg: 42n, sec: 42n, latestSecondary: true }), "f, epochAndRound and gas fields kept");
    assert.equal(BigInt(Object.values(diff)[1]), transWord({ answer: -5n, obs: 77n, rec: NOW_S }), "int192 two's complement, then the two uint32 timestamps");
    assert.throws(() => O.dualAggregatorOverride({ aggregator: ETH_AGG, hotVars: hotWord({ agg: (1n << 32n) - 1n, sec: 0n }), accepted: { ...accepted, round: 1n << 32n }, recordedTimestamp: 1n }), { code: "AGGREGATOR_STATE_INVALID" });
    assert.throws(() => O.dualAggregatorOverride({ aggregator: ETH_AGG, hotVars: hot, accepted: { ...accepted, accepted: false }, recordedTimestamp: 1n }), { code: "AGGREGATOR_STATE_INVALID" }, "only an accepted report");
  });
  it("accountDataV38 equals the fixture's own GenericLogic formula; the prefilter keeps every borrower the move can flip", () => {
    const st = threeBorrowers();
    // B4: WETH debt (18 decimals at an 8-decimal price) so the debt's mulDivCeil rounds up
    st.users[addr(0xb4)] = { coll: { [WSTETH]: 5n * WAD + 3n }, debt: { [WETH]: 1_234_567_890_123_456_789n } };
    for (const a of [3_000n * E8, 2_850n * E8 + 7n, 1n, 10n ** 13n + 3n]) {
      const market = { reserves: st.reserves.map((r) => ({ ...r, unit: 10n ** r.cfg.decimals, cfg: { liquidationThreshold: r.cfg.lt } })), eModes: new Map() };
      for (const b of [B1, B2, B3, addr(0xb4)]) {
        const u = st.users[b];
        const user = { config: 0n, eMode: 0n, balances: st.reserves.map((r) => ({ coll: u.coll[r.asset] ?? 0n, debt: u.debt[r.asset] ?? 0n })) };
        user.config = st.reserves.reduce((c, r, i) => c | (user.balances[i].debt > 0n ? 1n << (2n * r.id) : 0n) | (user.balances[i].coll > 0n ? 1n << (2n * r.id + 1n) : 0n), 0n);
        const got = O.accountDataV38({ market, user, prices: st.reserves.map((r) => pricesAt(a)[r.asset]) });
        const want = accountOf(st, u, pricesAt(a));
        assert.deepEqual([got.totalCollateralBase, got.totalDebtBase, got.healthFactor], [want[0], want[1], want[5]]);
      }
    }
    // wadDiv rounds half up: sum(c x LT) = d x 1e4 - 1 with d >= 2e18 is HF == 1e18 exactly (a floor division gives 1e18 - 1)
    const LT = 7_777n;
    let d = ((2n * WAD) / 100n + 1n) * 100n;
    while ((d * 10_000n) % LT !== 1n) d += 100n;
    const half = { reserves: [{ id: 0n, unit: WAD, cfg: { liquidationThreshold: LT } }, { id: 1n, unit: E6, cfg: { liquidationThreshold: 7_800n } }], eModes: new Map() };
    const hu = { config: (1n << 1n) | (1n << 2n), eMode: 0n, balances: [{ coll: ((d * 10_000n - 1n) / LT) * 10n ** 10n, debt: 0n }, { coll: 0n, debt: d / 100n }] };
    assert.deepEqual(O.accountDataV38({ market: half, user: hu, prices: [E8, E8] }), { totalCollateralBase: (d * 10_000n - 1n) / LT, totalDebtBase: d, healthFactor: WAD });
    // HF 1.031 survives a 3% drop only if 1.031 x 0.97 >= 1 (+10 bps slack): kept; a far-away account is not
    const rows = [{ ok: true, value: [0n, 1n, 0n, 0n, 0n, 1_031_250_000_000_000_000n] }, { ok: true, value: [0n, 1n, 0n, 0n, 0n, 2n * WAD] }, { ok: false }];
    const pre = O.prefilterAffected({ rows, borrowers: [B1, B2, B3], oldAnswer: 3_000n * E8, newAnswer: 2_910n * E8 });
    assert.deepEqual([pre.affected.map((a) => a.borrower), pre.dead, pre.unreadable, pre.truncated], [[B1], [B2], [B3], []], "R7: every row in exactly one list");
  });
});

describe("OEV P2 evaluator: new-answer HF, sizing, simulation and batching", () => {
  it("HF flips exactly at the new-answer boundary: A* is not liquidatable, A* - 1 is (and only that one is simulated)", async () => {
    // 10 WETH x 4000 x 82.5% = 33,000 USDC of debt: HF is EXACTLY 1e18 at A* = 4000e8 (ValidationLogic: not liquidatable)
    const st = oevChain({ users: { [B1]: ethUser(10n * WAD, 33_000n * E6) }, answer: 4_100n * E8 });
    st.profit[B1] = 300n * E6;
    st.rates[WETH] = { 500: 4_050n };
    const hfAt = (a) => accountOf(st, st.users[B1], pricesAt(a))[5];
    let [lo, hi] = [1n, 4_100n * E8];
    while (hi - lo > 1n) { const m = (lo + hi) / 2n; if (hfAt(m) >= WAD) hi = m; else lo = m; }
    assert.deepEqual([hi, hfAt(hi)], [4_000n * E8, WAD], "A* = the smallest answer with HF >= 1e18, and HF(A*) == 1e18");
    assert.ok(hfAt(hi - 1n) < WAD);
    const at = await evaluate(st, { trig: trigger(hi) });
    assert.equal(at.out.status, "OK");
    assert.deepEqual([at.by(B1).status, at.by(B1).error, at.by(B1).healthFactorAfter, at.out.options.length], ["NOT_LIQUIDATABLE", undefined, WAD, 0], "HF == 1e18 is not liquidatable (ValidationLogic), by the evaluator's own rule");
    assert.equal(at.nodes[0].sims + at.nodes[1].sims, 0);
    const below = await evaluate(st, { trig: trigger(hi - 1n) });
    const b = below.by(B1);
    assert.deepEqual([b.status, b.healthFactorAfter, b.healthFactorBefore, b.execution], ["BECOMES_LIQUIDATABLE", hfAt(hi - 1n), hfAt(4_100n * E8), "SIMULATED_READY"]);
    assert.equal(below.out.options.length, 1);
    const [o] = below.out.options;
    assert.deepEqual([o.kind, o.borrowers, o.debtAsset, o.collateralAssets, o.simulatedProfitDebt], ["SINGLE", [B1], USDC, [WETH], 300n * E6]);
    assert.equal(o.gasUnits, (900_000n * 12_000n) / 10_000n);
    assert.equal(o.expectedNetBeforeBidWei, o.profitWei - o.gasUnits * BASE_FEE);
    assert.match(o.calldataKeccak, /^0x[0-9a-f]{64}$/);
    assert.ok(o.calldataBytes > 4);
    assert.deepEqual(below.out.affected.changedReserves, [WETH, WSTETH], "WETH direct, wstETH through its capped adapter");
  });
  it("multi-borrower batch: one executeFlashSteps flashing the sum, liquidate + swap per borrower, kept when it beats the best single", async () => {
    const st = threeBorrowers();
    const { out, nodes } = await evaluate(st);
    assert.equal(out.status, "OK");
    assert.deepEqual(out.borrowers.map((x) => x.status).sort(), ["BECOMES_LIQUIDATABLE", "BECOMES_LIQUIDATABLE", "BECOMES_LIQUIDATABLE"]);
    assert.deepEqual(out.options.map((o) => o.kind), ["BATCH", "SINGLE", "SINGLE", "SINGLE"]);
    const [batch, ...singles] = out.options;
    assert.deepEqual(batch.borrowers, [B1, B2, B3], "highest single net first");
    assert.deepEqual(singles.map((s) => s.borrowers[0]), [B1, B2, B3]);
    assert.equal(batch.simulatedProfitDebt, 750n * E6);
    assert.equal(batch.gasUnits, ((400_000n + 3n * 500_000n) * 12_000n) / 10_000n);
    const perEth = 2_850n * E6;
    assert.equal(batch.expectedNetBeforeBidWei, debtUnitsToWei(750n * E6, perEth) - batch.gasUnits * BASE_FEE);
    assert.ok(batch.expectedNetBeforeBidWei > singles[0].expectedNetBeforeBidWei);
    assert.equal(batch.debtToCover, singles.reduce((a, s) => a + s.debtToCover, 0n));
    assert.equal(batch.flashAmount, singles.reduce((a, s) => a + s.flashAmount, 0n), "#832 round 3: the flash loan is the sum of the ACTUAL repayments");
    assert.deepEqual(out.batches, [{ debtAsset: USDC, borrowers: [B1, B2, B3], status: "KEPT", expectedNetBeforeBidWei: batch.expectedNetBeforeBidWei }]);
    // the batch calldata, rebuilt from the same items, hashes to the option's calldataKeccak and decodes to the plan
    const items = singles.map((s) => ({ borrower: s.borrowers[0], collateralAsset: s.collateralAssets[0], debtToCover: s.debtToCover, flashAmount: s.flashAmount, feeTier: 500n }));
    const binding = O.buildAaveV3BatchCall({ executor: EXEC, pool: D1.pool, router: V1.router, debtAsset: USDC, items });
    assert.equal(keccak256(Buffer.from(binding.data.slice(2), "hex")), batch.calldataKeccak);
    assert.equal(batch.calldataBytes, (binding.data.length - 2) / 2);
    const [kind, provider, loan, amount, steps, profitToken, minProfit] = E.abiDecode(FLASH_STEPS_ARGS, `0x${binding.data.slice(10)}`);
    assert.deepEqual([kind, provider, loan, amount, profitToken, minProfit, steps.length], [2n, D1.pool, USDC, batch.flashAmount, USDC, 1n, 6]);
    assert.throws(() => O.buildAaveV3BatchCall({ executor: EXEC, pool: D1.pool, router: V1.router, debtAsset: USDC, items: items.map((it, k) => (k ? it : { ...it, flashAmount: it.debtToCover + 1n })) }), /FLASH_AMOUNT_INVALID/);
    assert.deepEqual(steps.map((s) => s[0]), [D1.pool, V1.router, D1.pool, V1.router, D1.pool, V1.router], "each swap follows its own liquidation (live amount)");
    assert.deepEqual(steps.map((s) => s[2]), [WETH, USDC, WETH, USDC, WSTETH, USDC]);
    assert.deepEqual(liquidatedBorrowers(binding.data), [B1, B2, B3]);
    assert.equal(new Set(out.options.map((o) => o.calldataKeccak)).size, 4);
    assert.equal(nodes[0].sims, 10, "3 singles (probe + #833 R5 pull probe each) + 1 batch + its 3 per-item pull probes (R5), each on both providers");
  });
  it("a batch that does not beat its best single is recorded NOT_BETTER_THAN_SINGLE and not offered", async () => {
    const st = threeBorrowers({ batchHaircutBps: 7_000n });
    const { out } = await evaluate(st);
    assert.deepEqual(out.options.map((o) => o.kind), ["SINGLE", "SINGLE", "SINGLE"]);
    assert.equal(out.batches[0].status, "NOT_BETTER_THAN_SINGLE");
  });
  it("no executor configured: borrowers are found and sized, EXECUTOR_NOT_CONFIGURED, nothing simulated, no option", async () => {
    const { out, nodes } = await evaluate(threeBorrowers(), { executor: null });
    assert.equal(out.status, "OK");
    assert.deepEqual(out.borrowers.map((x) => x.execution), ["EXECUTOR_NOT_CONFIGURED", "EXECUTOR_NOT_CONFIGURED", "EXECUTOR_NOT_CONFIGURED"]);
    assert.ok(out.borrowers.every((x) => x.debtToCover > 0n));
    assert.deepEqual([out.options, nodes[0].sims + nodes[1].sims + nodes[0].estimates + nodes[1].estimates], [[], 0]);
  });
  it("QUOTE_SHORTFALL: a swap that cannot repay the flash loan refuses that borrower before any simulation", async () => {
    const st = threeBorrowers();
    st.rates = { [WETH]: { 500: 1_000n }, [WSTETH]: { 500: 1_000n } };
    const { out, nodes } = await evaluate(st);
    assert.deepEqual(out.borrowers.map((x) => x.execution), ["QUOTE_SHORTFALL", "QUOTE_SHORTFALL", "QUOTE_SHORTFALL"]);
    assert.deepEqual([out.options, nodes[0].sims], [[], 0]);
  });
  it("every simulation carries the override: the executor eth_call and eth_estimateGas revert without it", async () => {
    const st = threeBorrowers();
    const seen = [];
    const spy = (n) => ({ ...n, call: (m, p) => (p?.[0]?.to === EXEC && seen.push([m, p.length]), n.call(m, p)) });
    const nodes = [oevNode(st), oevNode(st)];
    const { out } = await evaluate(st, { nodes: nodes.map(spy) });
    assert.equal(out.options.length, 4);
    assert.ok(seen.length >= 16 && seen.every(([, len]) => len === 3), "[tx, block, stateOverride] on every executor call");
  });
});

describe("OEV P2 refusals (fail closed, named)", () => {
  it("REPORT_ALREADY_ONCHAIN: the round Aave reads, or a primary-path round, is at or past the trigger (no override, no simulation)", async () => {
    const st = threeBorrowers();
    const same = await evaluate(st, { trig: trigger(3_000n * E8, { observationsTimestamp: Number(OBS0) }) });
    assert.equal(same.out.status, "REPORT_ALREADY_ONCHAIN");
    assert.deepEqual([same.out.onchain.aaveRound & ((1n << 64n) - 1n), same.out.onchain.aaveObservationsTimestamp], [ROUND0, OBS0]);
    // another transmitter already landed the report through transmit(): the primary view has it, the Aave view not yet
    const t = OBS0 + 50n;
    const landed = threeBorrowers();
    landed.storage.set(13n, hotWord({ agg: ROUND0 + 1n, sec: ROUND0, latestSecondary: false }));
    landed.storage.set(transSlot(ROUND0 + 1n), transWord({ answer: 2_850n * E8, obs: t, rec: NOW_S - 2n }));
    const prim = await evaluate(landed);
    assert.equal(prim.out.status, "REPORT_ALREADY_ONCHAIN");
    for (const r of [same, prim]) assert.deepEqual([r.nodes[0].overrideReads, r.nodes[0].sims, r.nodes[0].estimates, r.out.options], [0, 0, 0, []]);
    // a later report than the primary round is still an opportunity
    assert.equal((await evaluate(landed, { trig: trigger(2_850n * E8, { observationsTimestamp: Number(t + 1n) }) })).out.status, "OK");
  });
  it("unknown feed -> asset mapping: FEED_UNMAPPED before any read; a changed AaveOracle source or proxy aggregator -> FEED_MAPPING_CHANGED", async () => {
    const st = threeBorrowers();
    const nodes = [oevNode(st), oevNode(st)];
    const q = await quorumOf(nodes);
    const before = nodes[0].methods.length;
    const out = await O.createOevOpportunityEvaluator({ settings: SETTINGS })({ trigger: trigger(1n, { aggregator: addr(0xbad) }), forwardData: forwardOf(trigger(1n)), quorum: q, deployment: D1, borrowers: [B1] });
    assert.deepEqual([out.status, nodes[0].methods.length - before], ["FEED_UNMAPPED", 0]);
    assert.equal((await evaluate(threeBorrowers({ sources: { [WETH]: addr(0x5050) } }))).out.status, "FEED_MAPPING_CHANGED");
    assert.equal((await evaluate(threeBorrowers({ spAggregator: addr(0x5051) }))).out.status, "FEED_MAPPING_CHANGED");
    assert.equal((await evaluate(threeBorrowers({ maxAnswer: 2_000n * E8 }))).out.status, "ANSWER_OUT_OF_RANGE");
  });
  it("stale pin: the pin before the hint's state block -> PIN_STALE; the bundle window passed -> TRIGGER_EXPIRED", async () => {
    const st = threeBorrowers();
    assert.equal((await evaluate(st, { trig: trigger(2_850n * E8, { stateBlock: Number(HEAD) + 1, blockTarget: { block: Number(HEAD) + 2, maxBlock: Number(HEAD) + 5 } }) })).out.status, "PIN_STALE");
    assert.equal((await evaluate(st, { trig: trigger(2_850n * E8, { stateBlock: Number(HEAD) - 4, blockTarget: { block: Number(HEAD) - 3, maxBlock: Number(HEAD) } }) })).out.status, "TRIGGER_EXPIRED");
  });
  it("provider disagreement: overridden reads, the aggregator storage word, or a provider ignoring the override -> refused", async () => {
    const st = threeBorrowers();
    const lie = { accountLie: (row, _b, v) => (v.overridden ? [...row.slice(0, 5), row[5] + 1n] : row) };
    assert.equal((await evaluate(st, { nodes: [oevNode(st), oevNode(st, lie)] })).out.status, "SIM_PROVIDER_DISAGREEMENT");
    assert.equal((await evaluate(st, { nodes: [oevNode(st), oevNode(st, { storageXor: 1n << 112n })] })).out.status, "SCAN_STATE_MISMATCH");
    assert.equal((await evaluate(st, { nodes: [oevNode(st), oevNode(st, { ignoreOverride: true })] })).out.status, "SIM_PROVIDER_DISAGREEMENT");
    assert.equal((await evaluate(st, { nodes: [oevNode(st, { ignoreOverride: true }), oevNode(st, { ignoreOverride: true })] })).out.status, "SIM_OVERRIDE_INEFFECTIVE");
    // the executor simulation itself disagreeing refuses that borrower (#833's 2-provider rule) and no batch includes it
    const sim = await evaluate(st, { nodes: [oevNode(st), oevNode(st, { profit: { ...st.profit, [B2]: 251n * E6 } })] });
    assert.equal(sim.by(B2).execution, "SIM_PROVIDER_DISAGREEMENT");
    assert.ok(sim.out.options.every((o) => !o.borrowers.includes(B2)));
    assert.deepEqual(sim.out.options[0].borrowers, [B1, B3]);
  });
  it("model checks: the exact model must equal getUserAccountData before (MODEL_MISMATCH) and after (SIM_MODEL_MISMATCH); a derived price moving past the feed -> PRICE_RATIO_OUT_OF_BOUND", async () => {
    const st = threeBorrowers();
    const before = { accountLie: (row, b, v) => (!v.overridden && b === B2 ? [row[0] + 1n, ...row.slice(1)] : row) };
    const r1 = await evaluate(st, { nodes: [oevNode(st, before), oevNode(st, before)] });
    assert.equal(r1.by(B2).status, "MODEL_MISMATCH");
    assert.deepEqual(r1.out.options[0].borrowers, [B1, B3]);
    const after = { accountLie: (row, b, v) => (v.overridden && b === B3 ? [...row.slice(0, 5), row[5] - 1n] : row) };
    assert.equal((await evaluate(st, { nodes: [oevNode(st, after), oevNode(st, after)] })).by(B3).status, "SIM_MODEL_MISMATCH");
    const skew = threeBorrowers({ priceHook: (p, overridden) => { if (overridden) p[WSTETH] = (p[WSTETH] * 9_900n) / 10_000n; } });
    assert.equal((await evaluate(skew)).out.status, "PRICE_RATIO_OUT_OF_BOUND");
    // the feed falls 5% but the capped price RISES: also outside [N/O, 1]
    const up = threeBorrowers({ priceHook: (p, overridden) => { if (overridden) p[WSTETH] = (p[WSTETH] * 10_600n) / 10_000n; } });
    assert.equal((await evaluate(up)).out.status, "PRICE_RATIO_OUT_OF_BOUND");
  });
});

describe("OEV P2 is disarmed: flags at 0 -> no sends", () => {
  it("only read-only RPC methods, no signer import, no signer plan in the output (even non-enumerable)", async () => {
    assert.equal(O.LIVE_BROADCAST_CAPABLE, false);
    const src = fs.readFileSync(path.join(HERE, "..", "..", "oev_opportunity_eval.mjs"), "utf8");
    assert.doesNotMatch(src, /evm_live_signer|process\.env|sendRaw|mev_sendBundle|eth_sendBundle|signDigest|privateKey/);
    const { out, nodes } = await evaluate(threeBorrowers());
    assert.equal(out.liveBroadcastCapable, false);
    for (const n of nodes) assert.ok(n.methods.every((m) => READ_ONLY_METHODS.has(m)), n.methods.join());
    assert.deepEqual([...new Set(nodes[0].methods)].sort(), ["eth_call", "eth_chainId", "eth_estimateGas", "eth_getBlockByNumber", "eth_getStorageAt"]);
    for (const o of out.options) assert.deepEqual(Object.getOwnPropertyNames(o).filter((k) => /livePlan|raw|sign/i.test(k)), []);
    assert.doesNotMatch(JSON.stringify(out, (_k, v) => (typeof v === "bigint" ? v.toString() : v)), /livePlan|rawTx|signature/);
  });
  it("latency with in-memory mocks: evaluate + simulate for 1 / 10 / 50 affected borrowers (diagnostic)", async (t) => {
    for (const n of [1, 10, 50]) {
      const users = Object.fromEntries(Array.from({ length: n }, (_, i) => [addr(0xc000 + i), ethUser(10n * WAD, (24_000n + BigInt(i)) * E6)]));
      const st = oevChain({ users });
      st.profit = Object.fromEntries(Object.keys(users).map((b, i) => [b, (300n - BigInt(i)) * E6]));
      const ms = [];
      for (let k = 0; k < 7; k++) {
        const { out } = await evaluate(st);
        assert.equal(out.options.filter((o) => o.kind === "SINGLE").length, n);
        ms.push(out.timing.totalMs);
      }
      ms.sort((a, b) => a - b);
      t.diagnostic(`affected=${n} p50=${ms[3].toFixed(1)}ms p99=${ms[6].toFixed(1)}ms (in-memory, 0 ms RPC)`);
    }
  });
});

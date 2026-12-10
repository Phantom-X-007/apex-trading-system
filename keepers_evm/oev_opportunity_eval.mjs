/**
 * APEX OEV P2 (Lane B) — Chainlink SVR oracle-update opportunity evaluator for Aave v3 (Ethereum Core). READ-ONLY and
 * DISARMED (LIVE_BROADCAST_CAPABLE = false): no key, no signer import, no send; the output holds no signer plan. Backrun
 * only: every option prices a tx placed AFTER the SVR update. Input: a decodeSvrHint trigger (svr_mevshare_listener.mjs,
 * P1: { kind, chainId, aggregator, answer, observationsTimestamp, stateBlock, blockTarget: { block, maxBlock } }), the
 * Aave v3 borrower index (#830) and the scan's openScanQuorum (the pin).
 * Wiring (checked at block 26590124 on publicnode + tenderly, byte-identical): AaveOracle.getSourceOfAsset of each `direct`
 * reserve = its feed's SECONDARY proxy, whose aggregator() = the pinned DualAggregator ("DualAggregator 1.0.0"); re-read at
 * every pin (FEED_MAPPING_CHANGED). Capped adapters (wstETH, weETH, rETH, cbETH, osETH, ETHx, rsETH, ezETH; LBTC, eBTC;
 * USDC) read the same proxies: their new prices are READ under the override (getAssetsPrices), never modelled.
 * DualAggregator (Sourcify full match, solc 0.8.24 storageLayout): s_hotVars slot 13 (latestAggregatorRoundId bits 48-79,
 * latestSecondaryRoundId 80-111, isLatestSecondary bit 240); s_transmissions mapping slot 17 (answer int192 bits 0-191,
 * observationsTimestamp 192-223, recordedTimestamp 224-255). transmitSecondary of a new report runs _report: round L+1 =
 * (answer, T, block.timestamp), latestSecondaryRoundId = L+1, which the secondary proxy reads. The override writes that.
 * Per trigger (every refusal is a named code):
 *   CHECK    TRIGGER_INVALID, FEED_UNMAPPED, PIN_STALE (pin < stateBlock), TRIGGER_EXPIRED (pin >= maxBlock)
 *   READ     1 round: both views' latestRoundData, min/maxAnswer, wiring, operator, every borrower's getUserAccountData
 *            (>= 2 providers byte-identical), slot 13 (eth_getStorageAt, identical). A view at or past the trigger's
 *            observationsTimestamp -> REPORT_ALREADY_ONCHAIN (hints can arrive after another transmitter landed it)
 *   OVERRIDE 1 round under the override: secondary view (SIM_OVERRIDE_INEFFECTIVE), prices, getUserAccountData of every
 *            prefiltered borrower; with it the positions (#832) of the 64 lowest HF (+1 round for any other it flips).
 *            Prefilter: HF_new >= HF_old x min(O,N)/max(O,N) when each changed price moves within O->N (+1 bps rounding,
 *            else PRICE_RATIO_OUT_OF_BOUND), so HF_old x lo < 1e18 x hi x (1 + 10 bps) keeps every flip
 *   MODEL    exact v3.8 HF (pure): == the pinned read at old prices (MODEL_MISMATCH), == the overridden read at new prices
 *            (SIM_MODEL_MISMATCH); liquidatable iff debt > 0 and HF < 1e18; sized by #832 (v3.8) at the new prices
 *   SIMULATE #833 quote + executor simulation, override on every provider's eth_call / eth_estimateGas (2 must agree);
 *            then per debt asset ONE batch (flash the sum, liquidate + swap each), kept when it beats its best single
 * Output: `options` ranked by expectedNetBeforeBidWei ({ kind, borrowers, gasUnits, calldataHash }) for P3; `timing`.
 */
import { SafetyError, defineFn, errText, keccak256 } from "../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { GET_USER_ACCOUNT_DATA_FN } from "./aave_v3_borrower_scan.mjs";
import { AAVE_V3_PERIPHERY, loadAaveV3Catalog, planAaveV3Candidate, readAaveV3SizingInputs, selectAaveV3Pair } from "./aave_v3_liquidation_inputs.mjs";
import { FN as XFN, GAS_HEADROOM_BPS, LIQUIDATION_CALL_SIG, UNIV3_VENUES, buildAaveV3LiquidationCall, createAaveV3ExecPlanner, simulateOnQuorum as simulate } from "./aave_v3_liquidation_exec.mjs";
import { FLASH_KIND, MODE_CALL, STEP_BUILDERS, bindV3Call, encodeFunctionCall } from "./executor_v3_encoder.mjs";
import { BPS, debtUnitsToWei } from "./flashloan_cascade_planner.mjs";

export const LIVE_BROADCAST_CAPABLE = false;
export const OEV_EVAL_SCHEMA = "apex.keepers_evm.oev_opportunity_eval.v1";
export const DUAL_AGGREGATOR_SLOTS = Object.freeze({ hotVars: 13n, transmissions: 17n });
export const MAX_AFFECTED = 64; // positions read and modelled per round (lowest HF first, then any the override flips)
export const MAX_PREFILTERED = 512; // getUserAccountData under the override
export const MAX_BATCH = 16; // the executor's MAX_STEPS 32 / (liquidation + swap)
export const PREFILTER_SLACK_BPS = 10n;
const [WAD, MAXU, M32] = [10n ** 18n, (1n << 256n) - 1n, (1n << 32n) - 1n];
const ZERO = "0x0000000000000000000000000000000000000000";

const feed = (name, secondaryProxy, direct) => Object.freeze({ feed: name, secondaryProxy, direct: Object.freeze(direct) });
/** chainId -> SVR DualAggregator -> { feed path, the secondary proxy AaveOracle reads, reserves priced at the answer }. */
export const SVR_AAVE_V3_FEEDS = Object.freeze({
  1: Object.freeze({
    "0x7c7fdfca295a787ded12bb5c1a49a8d2cc20e3f8": feed("eth-usd-svr", "0x5424384b256154046e9667ddfaaa5e550145215e", ["0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"]),
    "0xdc715c751f1cc129a6b47fedc87d9918a4580502": feed("btc-usd-svr", "0xb41e773f507f7a7ea890b1afb7d2b660c30c8b0a", [
      "0x18084fba666a33d37592fa2633fd49a74dd93a88", "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf", "0xc96de26018a54d51c097160568752c4e3bd6c364",
      "0xb0f70c0bd6fd87dbeb7c10dc692a2a6106817072", "0x72dfb2e44f59c5ad2bafe84314e5b99a7cd5075e"]), // tBTC, cbBTC, FBTC, BTC.b, cirBTC
    "0x64c67984a458513c6bab23a815916b1b1075cf3a": feed("link-usd-svr", "0xc7e9b623ed51f033b32ae7f1282b1ad62c28c183", ["0x514910771af9ca656af840dff83e8264ecf986ca"]),
    "0xcd07b31d85756098334eddc92de755deae8fe62f": feed("aave-usd-svr", "0xf02c1e2a3b77c1cacc72f72b44f7d0a4c62e4a85", ["0x7fc66500c84a76ad7e9c93437bfc5ac33e2ddae9"]),
    "0xcc31418a98f7afc4a9e2f8ea8fa6cbd4dbb4c9f7": feed("usdc-usd-svr", "0xea674bbc33ae708bc9eb4ba348b04e4eb55b496b", []), // USDC: capped adapter only
  }),
});
export const FN = Object.freeze({
  roundData: defineFn("latestRoundData()", [], ["uint80", "int256", "uint256", "uint256", "uint80"]), aggregator: defineFn("aggregator()", [], ["address"]),
  minAnswer: defineFn("minAnswer()", [], ["int256"]), maxAnswer: defineFn("maxAnswer()", [], ["int256"]),
  source: defineFn("getSourceOfAsset(address)", ["address"], ["address"]), prices: defineFn("getAssetsPrices(address[])", [{ array: "address" }], [{ array: "uint256" }]),
});

const refuse = (code, msg) => new SafetyError(code, msg);
const hex32 = (v) => `0x${v.toString(16).padStart(64, "0")}`;
const hashHex = (data) => keccak256(Buffer.from(data.slice(2), "hex"));
const byNet = (a, b) => (a.expectedNetBeforeBidWei !== b.expectedNetBeforeBidWei ? (a.expectedNetBeforeBidWei > b.expectedNetBeforeBidWei ? -1 : 1) : a.calldataHash < b.calldataHash ? -1 : 1);

/** Pure: a decodeSvrHint trigger -> typed fields, or throws TRIGGER_INVALID / FEED_UNMAPPED. */
export function validateSvrTrigger(t) {
  const ok = t && typeof t === "object" && t.kind === "svr_oracle_update" && /^-?\d{1,58}$/.test(String(t.answer)) && /^0x[0-9a-f]{40}$/.test(String(t.aggregator))
    && [t.observationsTimestamp, t.stateBlock, t.blockTarget?.block, t.blockTarget?.maxBlock].every(Number.isSafeInteger) && t.observationsTimestamp > 0
    && BigInt(t.observationsTimestamp) <= M32 && t.stateBlock < t.blockTarget.block && t.blockTarget.block <= t.blockTarget.maxBlock;
  if (!ok || BigInt(t.answer) <= 0n) throw refuse("TRIGGER_INVALID", "not a decodeSvrHint trigger with a positive answer and a block window");
  const f = SVR_AAVE_V3_FEEDS[t.chainId]?.[t.aggregator];
  if (!f) throw refuse("FEED_UNMAPPED", `no verified Aave v3 reserve mapping for aggregator ${t.aggregator} on chain ${String(t.chainId).slice(0, 12)}`);
  return { chainId: t.chainId, aggregator: t.aggregator, feed: f, answer: BigInt(t.answer), observationsTimestamp: BigInt(t.observationsTimestamp), stateBlock: BigInt(t.stateBlock), block: BigInt(t.blockTarget.block), maxBlock: BigInt(t.blockTarget.maxBlock), hintHash: t.hintHash ?? null };
}

/** Pure: the eth_call state override that publishes (answer, T) as DualAggregator._report would (transmitSecondary). */
export function dualAggregatorOverride({ aggregator, hotVars, answer, observationsTimestamp, recordedTimestamp }) {
  const round = ((hotVars >> 48n) & M32) + 1n;
  if (round > M32 || hotVars > MAXU || recordedTimestamp > M32) throw refuse("AGGREGATOR_STATE_INVALID", "round id or timestamp outside uint32");
  const hot = (hotVars & ~((M32 << 48n) | (M32 << 80n) | (0xffn << 240n))) | (round << 48n) | (round << 80n) | (1n << 240n);
  const tx = BigInt.asUintN(192, answer) | (observationsTimestamp << 192n) | (recordedTimestamp << 224n);
  const slot = hashHex(`0x${hex32(round).slice(2)}${hex32(DUAL_AGGREGATOR_SLOTS.transmissions).slice(2)}`);
  return { round, stateOverride: { [aggregator]: { stateDiff: { [hex32(DUAL_AGGREGATOR_SLOTS.hotVars)]: hex32(hot), [slot]: hex32(tx) } } } };
}

/**
 * Pure, exact: GenericLogic.calculateUserAccountData (aave-v3-origin feat/V3.8 @ aedc9dd4, :63-180) on #832's market and
 * user reads. Collateral floor(balance x price / unit), debt mulDivCeil, HF = wadDiv(sum(collateral x LT), debt) / 1e4.
 */
export function accountDataV38({ market, user, prices }) {
  const em = user.eMode === 0n ? null : market.eModes.get(Number(user.eMode));
  if (user.eMode !== 0n && !em) throw refuse("EMODE_UNKNOWN", `eMode ${user.eMode} is not in the catalog`);
  let coll = 0n, debt = 0n, ltSum = 0n;
  market.reserves.forEach((r, i) => {
    const { coll: a, debt: d } = user.balances[i];
    const v = (user.config >> (2n * r.id + 1n)) & 1n ? (a * prices[i]) / r.unit : 0n; // isUsingAsCollateral: floor
    [coll, ltSum] = [coll + v, ltSum + v * (em && ((em.bitmap >> r.id) & 1n) ? em.lt : r.cfg.liquidationThreshold)];
    if ((user.config >> (2n * r.id)) & 1n) debt += (d * prices[i] + r.unit - 1n) / r.unit;
  });
  return { totalCollateralBase: coll, totalDebtBase: debt, healthFactor: debt === 0n ? MAXU : (ltSum * WAD + debt / 2n) / debt / BPS };
}

/** Pure: borrowers that can reach HF < 1 when the feed moves from `oldAnswer` to `newAnswer` (lowest HF first). */
export function prefilterAffected({ rows, borrowers, oldAnswer, newAnswer }) {
  const [lo, hi] = oldAnswer < newAnswer ? [oldAnswer, newAnswer] : [newAnswer, oldAnswer];
  const hits = [];
  rows.forEach((r, i) => r.ok && r.value[1] > 0n && r.value[5] * lo * BPS < WAD * hi * (BPS + PREFILTER_SLACK_BPS) && hits.push({ borrower: borrowers[i], row: r.value }));
  hits.sort((a, b) => (a.row[5] !== b.row[5] ? (a.row[5] < b.row[5] ? -1 : 1) : a.borrower < b.borrower ? -1 : 1));
  return { affected: hits.slice(0, MAX_PREFILTERED), truncated: Math.max(0, hits.length - MAX_PREFILTERED), unreadable: rows.filter((r) => !r.ok).length };
}

/**
 * One executeFlashSteps for several borrowers sharing `debtAsset`: flash the sum of the sized ACTUAL repayments
 * (`flashAmount` = plan.borrowAmount, #832 round 3); per borrower liquidationCall(debtToCover request), then swap.
 */
export function buildAaveV3BatchCall({ executor, pool, router, debtAsset, items }) {
  for (const it of items) {
    if (typeof it.flashAmount !== "bigint" || it.flashAmount <= 0n || it.flashAmount > it.debtToCover) throw refuse("FLASH_AMOUNT_INVALID", "each item's flashAmount must be its actual repayment, 0 < flashAmount <= debtToCover");
  }
  const steps = items.flatMap((it) => {
    const same = it.collateralAsset === debtAsset;
    const liq = STEP_BUILDERS.raw({ target: pool, tokenIn: debtAsset, tokenOut: same ? undefined : it.collateralAsset, mode: MODE_CALL, amountIn: it.debtToCover,
      callData: encodeFunctionCall(LIQUIDATION_CALL_SIG, [it.collateralAsset, debtAsset, it.borrower, it.debtToCover, false]) });
    return same ? [liq] : [liq, STEP_BUILDERS.uniV3ExactInputSingle({ router, tokenIn: it.collateralAsset, tokenOut: debtAsset, fee: it.feeTier, recipient: executor })];
  });
  return bindV3Call("FLASH_STEPS", { flashKind: FLASH_KIND.AAVE, provider: pool, loanToken: debtAsset, amount: items.reduce((s, it) => s + it.flashAmount, 0n), steps, profitToken: debtAsset, minProfit: 1n });
}

async function storageWord(quorum, address, slot) {
  const got = (await Promise.allSettled(quorum.scanProviders.map((p) => p.call("eth_getStorageAt", [address, hex32(slot), { blockHash: quorum.head.hash, requireCanonical: true }]))))
    .filter((s) => s.status === "fulfilled" && /^0x[0-9a-fA-F]{1,64}$/.test(s.value)).map((s) => BigInt(s.value));
  if (got.length < 2) throw refuse("SCAN_QUORUM_UNMET", `${got.length} provider(s) read the aggregator storage, 2 required`);
  if (got.some((w) => w !== got[0])) throw refuse("SCAN_STATE_MISMATCH", "providers disagree on the aggregator's s_hotVars");
  return got[0];
}
const withOverride = (p, ov) => ({ provider: p.provider, call: (m, params = []) => p.call(m, m === "eth_call" || m === "eth_estimateGas" ? [...params, ov] : params) });

/**
 * evaluate({ trigger, quorum, deployment, borrowers }) -> the status record (never throws). settings: the keeper cascade
 * settings #833's planner takes; executors: chainId -> executor address (as aaveV3ExecutorsFromEnv).
 */
export function createOevOpportunityEvaluator({ executors = new Map(), settings, clock = () => performance.now() }) {
  const catalogs = new Map();
  const exec = createAaveV3ExecPlanner({ executors, settings, clock });
  return async ({ trigger, quorum, deployment, borrowers }) => {
    const out = { schema: OEV_EVAL_SCHEMA, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE, status: "OK", error: null, trigger: null, pin: null, onchain: null, affected: null, borrowers: [], batches: [], options: [], timing: {} };
    const t0 = clock();
    try {
      const t = validateSvrTrigger(trigger);
      const { head } = quorum;
      out.trigger = { hintHash: t.hintHash, aggregator: t.aggregator, feed: t.feed.feed, answer: t.answer, observationsTimestamp: t.observationsTimestamp, block: t.block, maxBlock: t.maxBlock };
      out.pin = { number: head.number, hash: head.hash };
      if (head.number < t.stateBlock) throw refuse("PIN_STALE", `pin ${head.number} is before the hint's state block ${t.stateBlock}`);
      if (head.number >= t.maxBlock) throw refuse("TRIGGER_EXPIRED", `pin ${head.number} is at or past the bundle window's last block ${t.maxBlock}`);
      const [chainId, per, executor] = [t.chainId, AAVE_V3_PERIPHERY[t.chainId], executors.get(t.chainId) ?? null];
      // READ: one parallel round (callMany + storage word; the catalog's 2 rounds only on the first trigger)
      const shared = [[t.aggregator, FN.roundData], [t.feed.secondaryProxy, FN.roundData], [t.feed.secondaryProxy, FN.aggregator], [t.aggregator, FN.minAnswer], [t.aggregator, FN.maxAnswer],
        ...t.feed.direct.map((a) => [per.oracle, FN.source, [a]]), ...(executor ? [[executor, XFN.operator]] : [])].map(([target, fn, args]) => ({ target, fn, args }));
      const [rows, hotVars, catalog] = await Promise.all([
        quorum.callMany([...shared, ...borrowers.map((b) => ({ target: deployment.pool, fn: GET_USER_ACCOUNT_DATA_FN, args: [b] }))]),
        storageWord(quorum, t.aggregator, DUAL_AGGREGATOR_SLOTS.hotVars),
        catalogs.get(chainId) ?? loadAaveV3Catalog({ quorum, chainId, deployment }).then((c) => (catalogs.set(chainId, c), c)),
      ]);
      const nWiring = 5 + t.feed.direct.length;
      const v = rows.slice(0, nWiring).map((r, i) => {
        if (!r.ok) throw refuse("ONCHAIN_READ_FAILED", `wiring read ${i} reverted or did not decode`);
        return r.value;
      });
      const [prim, aave, [spAggregator], [minAnswer], [maxAnswer]] = v;
      out.onchain = { primaryRound: prim[0], primaryObservationsTimestamp: prim[2], aaveRound: aave[0], aaveAnswer: aave[1], aaveObservationsTimestamp: aave[2] };
      if (prim[2] >= t.observationsTimestamp || aave[2] >= t.observationsTimestamp) {
        throw refuse("REPORT_ALREADY_ONCHAIN", `round ${prim[0]} (observed ${prim[2]}) / Aave view ${aave[0]} (observed ${aave[2]}) is at or past the trigger's ${t.observationsTimestamp}`);
      }
      if (spAggregator !== t.aggregator || v.slice(5).some(([s]) => s !== t.feed.secondaryProxy)) throw refuse("FEED_MAPPING_CHANGED", "AaveOracle source or proxy aggregator differs from the pinned mapping");
      if (t.answer < minAnswer || t.answer > maxAnswer) throw refuse("ANSWER_OUT_OF_RANGE", `answer ${t.answer} is outside [${minAnswer}, ${maxAnswer}]: transmitSecondary would revert`);
      if (aave[1] <= 0n) throw refuse("ORACLE_ANSWER_INVALID", `the Aave view answer ${aave[1]} is not positive`);
      const op = executor ? rows[nWiring] : null;
      const operator = op?.ok && op.value[0] !== ZERO ? op.value[0] : null;
      const pre = prefilterAffected({ rows: rows.slice(shared.length), borrowers, oldAnswer: aave[1], newAnswer: t.answer });
      const { round, stateOverride } = dualAggregatorOverride({ aggregator: t.aggregator, hotVars, answer: t.answer, observationsTimestamp: t.observationsTimestamp, recordedTimestamp: head.timestampS });
      const t1 = clock();
      // OVERRIDE: the post-update reads and, concurrently, the prefiltered positions (no override: balances do not move)
      const R = catalog.reserves;
      const positions = (list) => readAaveV3SizingInputs({ quorum, chainId, deployment, catalog, borrowers: list.map((a) => a.borrower) });
      const first = pre.affected.slice(0, MAX_AFFECTED);
      const [sim, p1] = await Promise.all([
        quorum.callMany([{ target: t.feed.secondaryProxy, fn: FN.roundData }, { target: per.oracle, fn: FN.prices, args: [R.map((r) => r.asset)] },
          ...pre.affected.map((a) => ({ target: deployment.pool, fn: GET_USER_ACCOUNT_DATA_FN, args: [a.borrower] }))], { mismatchCode: "SIM_PROVIDER_DISAGREEMENT", stateOverride }),
        positions(first),
      ]);
      const { market } = p1;
      if (!sim[0].ok || sim[0].value[1] !== t.answer || sim[0].value[2] !== t.observationsTimestamp) throw refuse("SIM_OVERRIDE_INEFFECTIVE", "the secondary proxy does not read the overridden round");
      if (!sim[1].ok || sim[1].value[0].length !== R.length) throw refuse("SIM_PRICES_UNREADABLE", "AaveOracle.getAssetsPrices under the override failed");
      const oldP = market.reserves.map((r) => r.price);
      const newP = sim[1].value[0];
      const [O, N] = [aave[1], t.answer];
      const [lo, hi] = O < N ? [O, N] : [N, O];
      const changed = R.filter((r, i) => newP[i] !== oldP[i]).map((r) => r.asset);
      newP.forEach((p, i) => {
        if (p !== oldP[i] && (p * O * BPS > oldP[i] * hi * (BPS + 1n) || p * O * (BPS + 1n) < oldP[i] * lo * BPS)) throw refuse("PRICE_RATIO_OUT_OF_BOUND", `${R[i].asset} moved ${oldP[i]} -> ${p}, outside the feed's move`);
        if (t.feed.direct.includes(R[i].asset) && p !== N) throw refuse("SIM_MODEL_MISMATCH", `direct reserve ${R[i].asset} reads ${p}, not the new answer`);
      });
      // beyond the first MAX_AFFECTED: only those the overridden read shows liquidatable (one more round, rarely needed)
      const flips = pre.affected.map((a, k) => ({ ...a, k })).slice(MAX_AFFECTED).filter(({ k }) => sim[2 + k].ok && sim[2 + k].value[1] > 0n && sim[2 + k].value[5] < WAD);
      const late = flips.slice(0, MAX_AFFECTED);
      const users = [...p1.users, ...(late.length ? (await positions(late)).users : [])];
      const modelled = [...first.map((a, k) => ({ ...a, k })), ...late];
      out.affected = { scanned: borrowers.length, unreadable: pre.unreadable, prefiltered: pre.affected.length, prefilterTruncated: pre.truncated, modelled: modelled.length,
        liquidatableNotModelled: flips.length - late.length, round, changedReserves: changed };
      // MODEL: exact HF before (== the pinned read) and after (== the overridden read); size the liquidatable ones
      const wi = R.findIndex((r) => r.asset === per.weth);
      const marketNew = { ...market, reserves: market.reserves.map((r, i) => ({ ...r, price: newP[i] })), wethPrice: newP[wi] };
      const cands = [];
      out.borrowers = modelled.map((a, i) => {
        const rec = { borrower: a.borrower, healthFactorBefore: a.row[5], healthFactorAfter: null };
        try {
          if (users[i].error) throw users[i].error;
          const b = accountDataV38({ market, user: users[i], prices: oldP });
          if (b.totalCollateralBase !== a.row[0] || b.totalDebtBase !== a.row[1] || b.healthFactor !== a.row[5]) throw refuse("MODEL_MISMATCH", "the v3.8 model at the pinned prices differs from getUserAccountData");
          const after = accountDataV38({ market, user: users[i], prices: newP });
          const s = sim[2 + a.k];
          if (!s.ok || s.value[0] !== after.totalCollateralBase || s.value[1] !== after.totalDebtBase || s.value[5] !== after.healthFactor) throw refuse("SIM_MODEL_MISMATCH", "the v3.8 model at the new prices differs from the overridden getUserAccountData");
          rec.healthFactorAfter = after.healthFactor;
          if (!(after.totalDebtBase > 0n && after.healthFactor < WAD)) return { ...rec, status: "NOT_LIQUIDATABLE" };
          const sizing = planAaveV3Candidate({ market: marketNew, pair: selectAaveV3Pair({ market: marketNew, user: users[i], account: after }), account: after, gasPriceWei: head.baseFeePerGas, eMode: users[i].eMode });
          cands.push({ idx: i, borrower: a.borrower, totalDebtBase: after.totalDebtBase, healthFactor: after.healthFactor, sizing });
          return { ...rec, status: a.row[5] < WAD ? "LIQUIDATABLE" : "BECOMES_LIQUIDATABLE", debtAsset: sizing.debtAsset, collateralAsset: sizing.collateralAsset, debtToCover: sizing.plan?.debtToCover ?? null };
        } catch (e) {
          return { ...rec, status: e?.code ?? "EVAL_ERROR", error: errText(e, 160) };
        }
      });
      const t2 = clock();
      // SIMULATE: #833's quote + executor simulation, every provider's eth_call / eth_estimateGas carrying the override
      const qx = { ...quorum, scanProviders: quorum.scanProviders.map((p) => withOverride(p, stateOverride)) };
      const x = cands.length ? await exec({ quorum: qx, chainId, deployment, candidates: cands }) : { results: [] };
      const router = UNIV3_VENUES[chainId]?.router;
      const singles = [];
      x.results.forEach((r, k) => {
        const c = cands[k];
        Object.assign(out.borrowers[c.idx], { execution: r.status, ...(r.error ? { executionError: r.error } : {}) });
        if (typeof r.netProfitWei !== "bigint") return;
        const z = c.sizing;
        const item = { borrower: c.borrower, collateralAsset: z.collateralAsset, debtToCover: z.plan.debtToCover, flashAmount: z.plan.borrowAmount, feeTier: r.quote.feeTier ?? undefined };
        const data = buildAaveV3LiquidationCall({ executor, pool: deployment.pool, router, debtAsset: z.debtAsset, ...item, debtUnitsPerEth: z.debtUnitsPerEth, minNetProfitWei: settings.minNetProfitWei }).data;
        singles.push({ kind: "SINGLE", borrowers: [c.borrower], debtAsset: z.debtAsset, collateralAssets: [z.collateralAsset], debtToCover: item.debtToCover, flashAmount: item.flashAmount, expectedNetBeforeBidWei: r.netProfitWei,
          profitWei: r.profitWei, simulatedProfitDebt: r.simulatedProfit, gasUnits: r.gasUnits, gasCostWei: r.gasCostWei, calldataHash: hashHex(data), item, debtUnitsPerEth: z.debtUnitsPerEth });
      });
      const t3 = clock();
      // BATCH: per debt asset, every profitable single in one call (one more simulation round, all groups in parallel)
      const groups = new Map();
      for (const s of singles) if (s.expectedNetBeforeBidWei > 0n) (groups.get(s.debtAsset) ?? groups.set(s.debtAsset, []).get(s.debtAsset)).push(s);
      const kept = await Promise.all([...groups].filter(([, g]) => g.length > 1).map(async ([debtAsset, g]) => {
        const top = [...g].sort(byNet).slice(0, MAX_BATCH);
        const rec = { debtAsset, borrowers: top.map((s) => s.borrowers[0]) };
        try {
          const binding = buildAaveV3BatchCall({ executor, pool: deployment.pool, router, debtAsset, items: top.map((s) => s.item) });
          const r = await simulate(qx, { executor, operator, binding });
          const gasUnits = (r.gasEstimate * GAS_HEADROOM_BPS) / BPS;
          const profitWei = debtUnitsToWei(r.actual, top[0].debtUnitsPerEth);
          const opt = { kind: "BATCH", borrowers: rec.borrowers, debtAsset, collateralAssets: top.map((s) => s.item.collateralAsset), debtToCover: top.reduce((a, s) => a + s.debtToCover, 0n), flashAmount: top.reduce((a, s) => a + s.flashAmount, 0n),
            expectedNetBeforeBidWei: profitWei - gasUnits * head.baseFeePerGas, profitWei, simulatedProfitDebt: r.actual, gasUnits, gasCostWei: gasUnits * head.baseFeePerGas, calldataHash: hashHex(binding.data) };
          const better = opt.expectedNetBeforeBidWei > top[0].expectedNetBeforeBidWei;
          out.batches.push({ ...rec, status: better ? "KEPT" : "NOT_BETTER_THAN_SINGLE", expectedNetBeforeBidWei: opt.expectedNetBeforeBidWei });
          return better ? opt : null;
        } catch (e) {
          out.batches.push({ ...rec, status: e?.code ?? "BATCH_ERROR", error: errText(e, 160) });
          return null;
        }
      }));
      out.options = [...singles.filter((s) => s.expectedNetBeforeBidWei > 0n).map(({ item, debtUnitsPerEth, ...s }) => s), ...kept.filter(Boolean)].sort(byNet);
      Object.assign(out.timing, { readMs: t1 - t0, overrideMs: t2 - t1, quoteSimMs: t3 - t2, batchMs: clock() - t3 });
    } catch (e) {
      Object.assign(out, { status: e?.code ?? "EVAL_ERROR", error: errText(e, 200) });
    }
    out.timing.totalMs = clock() - t0;
    return out;
  };
}

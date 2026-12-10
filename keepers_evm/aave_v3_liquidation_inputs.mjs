/**
 * APEX W69 (Lane B) — Aave v3 liquidation sizing inputs (PR 2 of 3, on top of aave_v3_borrower_scan.mjs). READ-ONLY:
 * nothing here reads a key, signs or sends (LIVE_BROADCAST_CAPABLE = false); the result is status-only.
 *
 * Every read comes from the borrower scan's own openScanQuorum (same pinned block hash, >= 2 distinct providers,
 * attested Multicall3 batches, byte-identical answers). Per cycle and chain (state transitions):
 *   CATALOG (once, and again after a change): wiring + reserve list + configured eMode ids, then per reserve its
 *           getReserveData (id, aToken, variable debt token) and the underlying decimals(). 2 extra rounds, first cycle
 *   READ    ONE parallel round per provider for all candidates: a shared callMany (wiring re-checked, reserve list
 *           == catalog, AaveOracle BASE_CURRENCY_UNIT + getAssetsPrices, flash premium, per reserve its config
 *           bitmap / grace period / virtual balance / aToken totalSupply / underlying decimals() / underlying
 *           balanceOf(aToken) (what the reserve can pay out), per eMode its
 *           bonus + collateral bitmap) and, concurrently, one callMany per candidate (user config bitmap, eMode,
 *           aToken + variable debt balanceOf on every reserve). No sized value comes from the catalog cache: each
 *           cached field is re-read in this round and compared (AAVE_CATALOG_CHANGED) or used from this round.
 *   SELECT  per candidate the (debt, collateral) pair and request with the largest oracle-valued net (collateral
 *           received - actual repayment - flash fee) of what v3.8 EXECUTES for it (aaveV38Executed: close-factor cap,
 *           collateral limit that can reduce the repayment, protocol fee, dust revert, collateral the reserve can
 *           pay out in underlying); the Pool flash capacity bounds the actual repayment, never the request (exact
 *           search: bestAaveV38Request); ties by compareAaveChoices only
 *   PLAN    sizeEvmFlashloanLiquidation(ruleset AAVE_V3_8): lender = the Pool's own flashloan (capacity =
 *           min(virtual balance, aToken totalSupply, underlying balanceOf(aToken)) of the debt reserve, FLASHLOAN_ENABLED bit 63 on, active, not
 *           paused; fee = FLASHLOAN_PREMIUM_TOTAL); gas rounds UP once over the exact WETH/debt price ratio; the swap is an ORACLE_MARK valuation only
 *           (zero-fee, negligible-impact pool at oracle prices): `swapLeg.breakevenOut` is what a real swap of
 *           `amountIn` must return. Swap pools, gas estimate and a signer plan are PR 3.
 * Failure modes: a shared read that fails or disagrees refuses every candidate of that chain with its code; a
 * candidate's own read failing or disagreeing refuses only that candidate (SIZING_STATE_MISMATCH, SCAN_QUORUM_UNMET,
 * ...). A WETH price of 0 refuses the chain (WETH_PRICE_ZERO: every gas conversion needs it). A used reserve with
 * oracle price 0 (ORACLE_PRICE_ZERO) or bitmap decimals != token decimals (RESERVE_DECIMALS_MISMATCH), an unknown
 * eMode (EMODE_UNKNOWN), a debt reserve the Pool will not flash-lend (FLASHLOAN_DISABLED / FLASHLOAN_NO_CAPACITY), a
 * pair with no dust-safe size (MUST_NOT_LEAVE_DUST), collateral the reserve cannot pay out at any executable size
 * (COLLATERAL_LIQUIDITY_SHORT; receiving aTokens instead is not modelled) or no liquidatable pair refuse that candidate.
 */
import { SafetyError, defineFn, errText } from "../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { AAVE_RULESET_V3_8, BPS, aaveV38Executed, aaveV38StructuralRequests, compareAaveChoices, flashFee, sizeEvmFlashloanLiquidation } from "./flashloan_cascade_planner.mjs";

export { compareAaveChoices };

export const LIVE_BROADCAST_CAPABLE = false;
/** aave-dao/aave-v3-origin branch feat/V3.8 @ aedc9dd4, src/contracts/instances/PoolInstance.sol:15; read on chain. */
export const AAVE_V3_POOL_REVISION = 12n;
export const AAVE_BASE_CURRENCY_UNIT = 10n ** 8n;
export const MAX_SIZED_CANDIDATES = 16;
/** Planning upper bound for flashloan + liquidationCall + swap; PR 3 replaces it with a simulated estimate. */
export const AAVE_V3_LIQUIDATION_GAS_UNITS = 1_000_000n;
const ORACLE_MARK_DEPTH = 10n ** 30n;

/**
 * ORACLE / AAVE_PROTOCOL_DATA_PROVIDER / WETH_UNDERLYING from bgd-labs/aave-address-book @ b47b10b6
 * src/AaveV3{Ethereum,Base,Arbitrum}.sol, and on chain 2026-12-09 on 2 public providers per chain:
 * PoolAddressesProvider.getPriceOracle() / getPoolDataProvider() return exactly these (blocks 26589619, 67963090,
 * 531594782), POOL_REVISION() = 12, AaveOracle.BASE_CURRENCY_UNIT() = 1e8, WETH is a listed reserve. Every catalog
 * load and every sizing round re-reads the getters and refuses AAVE_WIRING_CHANGED on any difference. The address
 * book's UI_POOL_DATA_PROVIDER is not used: it is not registered in the PoolAddressesProvider (so it cannot be checked
 * there) and its struct layout changes between periphery releases; the Pool's own getters are read instead.
 */
export const AAVE_V3_PERIPHERY = Object.freeze({
  1: Object.freeze({ oracle: "0x54586be62e3c3580375ae3723c145253060ca0c2", dataProvider: "0x0a16f2fcc0d44fae41cc54e079281d84a363becd", weth: "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2" }),
  8453: Object.freeze({ oracle: "0x2cc0fc26ed4563a5ce5e8bdcfe1a2878676ae156", dataProvider: "0x0f43731eb8d45a581f4a36dd74f5f358bc90c73a", weth: "0x4200000000000000000000000000000000000006" }),
  42161: Object.freeze({ oracle: "0xb56c2f0b653b2e0b10c9b928c8580ac5df02c7c7", dataProvider: "0x243aa95cac2a25651eda86e80bee66114413c43b", weth: "0x82af49447d8a07e3bd95bd0d56f35241523fbab1" }),
});

const U = (n) => Array(n).fill("uint256");
/** IPool / IPoolAddressesProvider / IAaveOracle (aave-v3-origin feat/V3.8). getReserveData: DataTypes.ReserveDataLegacy. */
export const FN = Object.freeze({
  revision: defineFn("POOL_REVISION()", [], U(1)),
  getPool: defineFn("getPool()", [], ["address"]),
  getPriceOracle: defineFn("getPriceOracle()", [], ["address"]),
  getPoolDataProvider: defineFn("getPoolDataProvider()", [], ["address"]),
  reservesList: defineFn("getReservesList()", [], [{ array: "address" }]),
  premium: defineFn("FLASHLOAN_PREMIUM_TOTAL()", [], ["uint128"]),
  baseUnit: defineFn("BASE_CURRENCY_UNIT()", [], U(1)),
  prices: defineFn("getAssetsPrices(address[])", [{ array: "address" }], [{ array: "uint256" }]),
  reserveData: defineFn("getReserveData(address)", ["address"], ["uint256", "uint128", "uint128", "uint128", "uint128", "uint128", "uint40", "uint16", "address", "address", "address", "address", "uint128", "uint128", "uint128"]),
  grace: defineFn("getLiquidationGracePeriod(address)", ["address"], ["uint40"]),
  virtualBalance: defineFn("getVirtualUnderlyingBalance(address)", ["address"], ["uint128"]),
  decimals: defineFn("decimals()", [], ["uint8"]),
  totalSupply: defineFn("totalSupply()", [], U(1)),
  eModeConfig: defineFn("getEModeCategoryCollateralConfig(uint8)", ["uint8"], ["uint16", "uint16", "uint16"]),
  eModeBitmap: defineFn("getEModeCategoryCollateralBitmap(uint8)", ["uint8"], ["uint128"]),
  userConfig: defineFn("getUserConfiguration(address)", ["address"], U(1)),
  userEMode: defineFn("getUserEMode(address)", ["address"], U(1)),
  balanceOf: defineFn("balanceOf(address)", ["address"], U(1)),
});

/** ReserveConfiguration.sol (feat/V3.8) lines 13-48: bit positions and masks of the reserve configuration word. */
export function decodeReserveConfiguration(word) {
  if (typeof word !== "bigint" || word < 0n || word >> 256n) throw new SafetyError("RESERVE_CONFIG_INVALID", "configuration is not a uint256");
  const f = (at, bits) => (word >> BigInt(at)) & ((1n << BigInt(bits)) - 1n);
  return {
    ltv: f(0, 16), liquidationThreshold: f(16, 16), liquidationBonus: f(32, 16), decimals: f(48, 8),
    active: f(56, 1) === 1n, frozen: f(57, 1) === 1n, borrowingEnabled: f(58, 1) === 1n, paused: f(60, 1) === 1n,
    flashLoanEnabled: f(63, 1) === 1n, // FLASHLOAN_ENABLED_START_BIT_POSITION = 63 (ReserveConfiguration.sol:44)
    reserveFactor: f(64, 16), liquidationProtocolFee: f(152, 16),
  };
}

const refuse = (code, msg) => new SafetyError(code, msg);
const ceilDiv = (a, b) => (a === 0n ? 0n : (a + b - 1n) / b);
const valuesOf = (rows) => rows.map((r, i) => {
  if (!r.ok) throw refuse("SIZING_FIELD_MISSING", `read ${i} reverted or did not decode`);
  return r.value;
});
const opts = { mismatchCode: "SIZING_STATE_MISMATCH" };

/** deployment: { pool, addressesProvider } of aave_v3_borrower_scan's AAVE_V3_DEPLOYMENTS[chainId]. */
function wiring(chainId, { pool, addressesProvider: pap } = {}) {
  const per = AAVE_V3_PERIPHERY[chainId];
  if (!per || !pool || !pap) throw refuse("CHAIN_UNSUPPORTED", `no verified Aave v3 periphery for chain ${String(chainId).slice(0, 12)}`);
  const calls = [{ target: pool, fn: FN.revision }, { target: pap, fn: FN.getPool }, { target: pap, fn: FN.getPriceOracle }, { target: pap, fn: FN.getPoolDataProvider }, { target: pool, fn: FN.reservesList }];
  const check = (v) => {
    if (v[0][0] !== AAVE_V3_POOL_REVISION) throw refuse("POOL_REVISION_UNSUPPORTED", `POOL_REVISION ${v[0][0]} is not ${AAVE_V3_POOL_REVISION}`);
    if (v[1][0] !== pool || v[2][0] !== per.oracle || v[3][0] !== per.dataProvider) throw refuse("AAVE_WIRING_CHANGED", "PoolAddressesProvider no longer returns the verified Pool / oracle / data provider");
    return v[4][0];
  };
  return { pool, per, calls, check };
}

/** Catalog of the chain's reserves and configured eMode ids, read at the quorum's pin (2 rounds). */
export async function loadAaveV3Catalog({ quorum, chainId, deployment }) {
  const w = wiring(chainId, deployment);
  const ids = Array.from({ length: 255 }, (_, i) => BigInt(i + 1));
  const r1 = valuesOf(await quorum.callMany([...w.calls, ...ids.map((id) => ({ target: w.pool, fn: FN.eModeConfig, args: [id] }))], opts));
  const assets = w.check(r1);
  if (!assets.includes(w.per.weth)) throw refuse("AAVE_WIRING_CHANGED", "WETH is not a listed reserve");
  const r2 = await quorum.callMany([...assets.map((a) => ({ target: w.pool, fn: FN.reserveData, args: [a] })), ...assets.map((a) => ({ target: a, fn: FN.decimals }))], opts);
  const rd = valuesOf(r2.slice(0, assets.length));
  return {
    chainId,
    eModes: ids.filter((_, i) => r1[5 + i][1] !== 0n).map(Number), // configured categories have a liquidation threshold
    reserves: assets.map((asset, i) => ({ asset, id: rd[i][7], aToken: rd[i][8], vDebt: rd[i][10], tokenDecimals: r2[assets.length + i].ok ? r2[assets.length + i].value[0] : null })),
  };
}

const PER_RESERVE = 6; // getReserveData, grace period, virtual balance, aToken totalSupply, underlying decimals(), underlying balanceOf(aToken)

/**
 * The shared reads (pinned market state). Throws its code for every candidate on any failure. `rows` are the raw
 * callMany rows: every row must decode except an underlying's decimals() (a token without one is a per-reserve
 * RESERVE_DECIMALS_MISMATCH, as in the catalog). Nothing here comes from the catalog cache: the catalog only says
 * which calls to make, and every value it holds (reserve list, id, aToken, variable debt token, decimals) is read
 * again in this same pinned round and either compared (a change -> AAVE_CATALOG_CHANGED, catalog dropped) or used
 * from this round (decimals); eMode bonus and bitmap are this round's, and an eMode id outside the catalog is
 * refused (EMODE_UNKNOWN), never sized.
 */
function parseMarket(w, catalog, rows, blockTs) {
  const R = catalog.reserves;
  const decimalsRow = (i) => 8 + PER_RESERVE * i + 4;
  const isDecimalsRow = (k) => k >= 8 && k < 8 + PER_RESERVE * R.length && (k - 8) % PER_RESERVE === 4;
  const v = rows.map((r, k) => {
    if (isDecimalsRow(k)) return r.ok ? r.value : null;
    if (!r.ok) throw refuse("SIZING_FIELD_MISSING", `read ${k} reverted or did not decode`);
    return r.value;
  });
  const assets = w.check(v);
  if (assets.length !== R.length || assets.some((a, i) => a !== R[i].asset)) throw refuse("AAVE_CATALOG_CHANGED", "reserve list changed since the catalog was read");
  const [[baseUnit], [prices], [premium]] = v.slice(5, 8);
  if (baseUnit !== AAVE_BASE_CURRENCY_UNIT) throw refuse("ORACLE_BASE_UNIT_UNSUPPORTED", `BASE_CURRENCY_UNIT ${baseUnit}`);
  if (prices.length !== assets.length) throw refuse("ORACLE_PRICES_LENGTH_MISMATCH", `${prices.length} prices for ${assets.length} reserves`);
  // every candidate's gas is converted through the WETH price: a zero there refuses the whole chain, by its own name
  const wethPrice = prices[assets.indexOf(w.per.weth)];
  if (wethPrice === 0n) throw refuse("WETH_PRICE_ZERO", "the oracle prices WETH at 0: gas cannot be converted into any debt asset");
  const reserves = R.map((r, i) => {
    const [rd, [grace], [virtualBalance], [aTokenSupply]] = v.slice(8 + PER_RESERVE * i, 12 + PER_RESERVE * i);
    const [underlyingBalance] = v[8 + PER_RESERVE * i + 5]; // underlying.balanceOf(aToken): what the aToken can transfer out
    if (rd[7] !== r.id || rd[8] !== r.aToken || rd[10] !== r.vDebt) throw refuse("AAVE_CATALOG_CHANGED", `reserve ${r.asset} tokens or id changed`);
    const tokenDecimals = v[decimalsRow(i)]?.[0] ?? null; // this round's (pinned, agreed) answer, not the catalog's
    const cfg = decodeReserveConfiguration(rd[0]);
    const problem = prices[i] === 0n ? "ORACLE_PRICE_ZERO" : tokenDecimals !== cfg.decimals ? "RESERVE_DECIMALS_MISMATCH" : null;
    // flashLoanSimple on this reserve (ValidationLogic.sol:228-237 validateFlashloanSimple, feat/V3.8): not paused,
    // active, FLASHLOAN_ENABLED (bit 63), amount <= aToken.totalSupply(); FlashLoanLogic.sol:180 then subtracts the
    // amount from virtualUnderlyingBalance (checked uint128) and :182 transfers it out of the aToken (AToken.sol:156-158).
    // Frozen blocks neither flashLoanSimple nor liquidationCall.
    const capacity = [virtualBalance, aTokenSupply, underlyingBalance].reduce((a, b) => (a < b ? a : b));
    const flash = { enabled: cfg.active && !cfg.paused && cfg.flashLoanEnabled, capacity };
    // ValidationLogic.sol:263-279 (feat/V3.8): both reserves active, not paused, grace period ended (< block.timestamp)
    // index: the reserve's position in getReservesList() at this pin (== the catalog's, checked above): the tie key
    return { ...r, index: i, tokenDecimals, cfg, price: prices[i], unit: 10n ** cfg.decimals, open: cfg.active && !cfg.paused && grace < blockTs, problem, virtualBalance, aTokenSupply, underlyingBalance, flash };
  });
  const at = 8 + PER_RESERVE * reserves.length;
  const eModes = new Map(catalog.eModes.map((id, k) => [id, { lt: v[at + 2 * k][1], bonus: v[at + 2 * k][2], bitmap: v[at + 2 * k + 1][0] }]));
  return { reserves, premium, eModes, wethPrice };
}

/**
 * ONE parallel round per provider: the shared callMany and every candidate's callMany in flight together.
 * -> { market, users: [{ config, eMode, balances: [{ coll, debt }] } | { error }] }; throws the shared failure.
 */
export async function readAaveV3SizingInputs({ quorum, chainId, deployment, catalog, borrowers }) {
  const w = wiring(chainId, deployment);
  const R = catalog.reserves;
  const shared = [...w.calls, { target: w.per.oracle, fn: FN.baseUnit }, { target: w.per.oracle, fn: FN.prices, args: [R.map((r) => r.asset)] }, { target: w.pool, fn: FN.premium },
    ...R.flatMap((r) => [{ target: w.pool, fn: FN.reserveData, args: [r.asset] }, { target: w.pool, fn: FN.grace, args: [r.asset] }, { target: w.pool, fn: FN.virtualBalance, args: [r.asset] },
      { target: r.aToken, fn: FN.totalSupply }, { target: r.asset, fn: FN.decimals }, { target: r.asset, fn: FN.balanceOf, args: [r.aToken] }]),
    ...catalog.eModes.flatMap((id) => [{ target: w.pool, fn: FN.eModeConfig, args: [BigInt(id)] }, { target: w.pool, fn: FN.eModeBitmap, args: [BigInt(id)] }])];
  const perUser = (u) => [{ target: w.pool, fn: FN.userConfig, args: [u] }, { target: w.pool, fn: FN.userEMode, args: [u] }, ...R.flatMap((r) => [{ target: r.aToken, fn: FN.balanceOf, args: [u] }, { target: r.vDebt, fn: FN.balanceOf, args: [u] }])];
  const [s, ...us] = await Promise.allSettled([quorum.callMany(shared, opts), ...borrowers.map((u) => quorum.callMany(perUser(u), opts))]);
  if (s.status === "rejected") throw s.reason;
  const market = parseMarket(w, catalog, s.value, quorum.head.timestampS);
  const users = us.map((r) => {
    if (r.status === "rejected") return { error: r.reason };
    try {
      const v = valuesOf(r.value);
      return { config: v[0][0], eMode: v[1][0], balances: R.map((_, i) => ({ coll: v[2 + 2 * i][0], debt: v[3 + 2 * i][0] })) };
    } catch (e) {
      return { error: e };
    }
  });
  return { market, users };
}

/** Cap on aaveV38Executed evaluations per pair search; exceeding it refuses the candidate (SIZING_SEARCH_BUDGET). */
export const MAX_PAIR_SEARCH_EVALS = 200_000;

/**
 * Oracle-valued net (base currency, 1e8) of ONE executed liquidation (an aaveV38Executed result): proceeds rounded
 * DOWN, every cost rounded UP:
 *   proceedsBase = floor(collateralReceived * collateralPrice / collateralUnit)
 *   repayBase    = ceil(actualDebtRepaid * debtPrice / debtUnit)
 *   flashFeeDebt = ceil(actualDebtRepaid * premium / 1e4)  (FlashLoanLogic.sol:178 percentMulCeil, feat/V3.8)
 *   flashFeeBase = ceil(flashFeeDebt * debtPrice / debtUnit);   netBase = proceeds - repay - flashFeeBase
 * The flash loan is the ACTUAL repayment (what LiquidationLogic.sol:445-449 pulls), not the request.
 */
export function aaveV38OracleNet(p, e, premiumBps) {
  const proceedsBase = (e.collateralReceived * p.collateral.price) / p.collateral.unit;
  const repayBase = ceilDiv(e.actualDebtRepaid * p.debt.price, p.debt.unit);
  const flashFeeDebt = flashFee(e.actualDebtRepaid, premiumBps);
  const flashFeeBase = ceilDiv(flashFeeDebt * p.debt.price, p.debt.unit);
  return { proceedsBase, repayBase, flashFeeDebt, flashFeeBase, bonusBase: proceedsBase - repayBase, netBase: proceedsBase - repayBase - flashFeeBase };
}

/**
 * The best request for ONE (debt, collateral) pair: over every request r in 1..cap, maximise aaveV38OracleNet of
 * aaveV38Executed(p, r) subject to — on step-1 OUTPUTS only — no revert (dust, collateral liquidity, ...),
 * 1 <= actualDebtRepaid <= capacity and netBase >= max(1, atLeast). Order: compareAaveChoices (higher net, smaller
 * actualDebtRepaid, then the LARGER request: an identical outcome, the full seizure region is represented by the cap;
 * `debtIndex` / `collateralIndex` are the pair's reserve indices). Exact, not sampled:
 *   - the structural requests (aaveV38StructuralRequests: full-seizure start, cap, whole reserve debt, prefix top) are
 *     evaluated directly;
 *   - on the dust-safe prefix 1..prefixTop the repayment IS r and every r is feasible. There proceeds depend on r only
 *     through floor chains that never decrease, and costs never decrease, so within one proceeds level the SMALLEST r is
 *     best: the scan walks the levels top-down (gallop + bisection to each level's first request). It stops once the
 *     rigorous linear bound netBase(r) <= r * kNum / kDen (all roundings dropped in the net's favour:
 *     kNum = debtPrice * ((bonus - 1e4 - premium) * 1e4 - (bonus - 1e4) * protocolFee), kDen = debtUnit * 1e8) falls
 *     below the incumbent, so no lower r can reach it. kNum <= 0: no prefix request can be positive; the scan is skipped.
 * -> { best: { request, e, choice, ...aaveV38OracleNet } | null, blocked: null | code, evals }
 */
export function bestAaveV38Request(p, { capacity, premiumBps, atLeast = 1n, debtIndex = 0, collateralIndex = 0 }) {
  let evals = 0;
  const ex = (r) => {
    if (++evals > MAX_PAIR_SEARCH_EVALS) throw refuse("SIZING_SEARCH_BUDGET", `more than ${MAX_PAIR_SEARCH_EVALS} step-1 evaluations for one pair`);
    return aaveV38Executed(p, r);
  };
  const s = aaveV38StructuralRequests(p, capacity);
  let best = null;
  let nonReverting = false;
  let funded = false;
  let liquidityShort = false;
  const consider = (r) => {
    const e = ex(r);
    if (e.reverts === "COLLATERAL_LIQUIDITY_SHORT") liquidityShort = true;
    if (e.reverts !== null) return;
    nonReverting = true;
    if (e.actualDebtRepaid < 1n || e.actualDebtRepaid > capacity) return;
    funded = true;
    const v = aaveV38OracleNet(p, e, premiumBps);
    if (v.netBase < 1n) return;
    const choice = { net: v.netBase, actualDebtRepaid: e.actualDebtRepaid, request: r, debtIndex, collateralIndex };
    if (!best || compareAaveChoices(choice, best.choice) < 0) best = { request: r, e, choice, ...v };
  };
  for (const r of s.requests) consider(r);
  const { bonus, protocolFeeBps: pf, price: cPrice, unit: cUnit } = p.collateral;
  const kNum = p.debt.price * ((bonus - BPS - premiumBps) * BPS - (bonus - BPS) * pf);
  const kDen = p.debt.unit * BPS * BPS;
  if (s.prefixTop >= 1n && kNum > 0n) {
    const level = (r) => (ex(r).collateralReceived * cPrice) / cUnit;
    let r = s.prefixTop;
    while (r >= 1n) {
      const floorNet = [atLeast, best?.netBase ?? 1n, 1n].reduce((a, b) => (a > b ? a : b));
      if (r * kNum < floorNet * kDen) break;
      const L = level(r);
      let good = r;
      let bad = 0n;
      for (let step = 1n; ; step *= 2n) {
        const q = r - step;
        if (q < 1n) break;
        if (level(q) === L) good = q;
        else { bad = q; break; }
      }
      while (good - bad > 1n) {
        const mid = (good + bad) / 2n;
        if (level(mid) === L) good = mid;
        else bad = mid;
      }
      consider(good);
      r = good - 1n;
    }
  }
  // no plan: COLLATERAL_LIQUIDITY_SHORT when the collateral reserve's payout limit rejected a request of this pair (a
  // structural one, or the one just above the prefix: the prefix ends there because of it), else the earlier codes
  const short = () => liquidityShort || (s.prefixTop < s.maxLiquidatableDebt && ex(s.prefixTop + 1n).reverts === "COLLATERAL_LIQUIDITY_SHORT");
  const blocked = best ? null : short() ? "COLLATERAL_LIQUIDITY_SHORT" : !nonReverting && s.prefixTop === 0n ? "MUST_NOT_LEAVE_DUST" : !funded && s.prefixTop === 0n ? "FLASHLOAN_CAPACITY_SHORT" : "ORACLE_NET_NOT_POSITIVE";
  return { best, blocked, evals };
}

/**
 * aaveV38Executed's input for one (debt, collateral) pair of a pinned market (debt/collateral entries as built in
 * selectAaveV3Pair: { r: reserve, amount, bonus }). collateral.liquidity is the collateral reserve's pinned payout
 * state (virtual balance, underlying balanceOf(aToken)); sameReserve when the repayment is flash-borrowed from it.
 */
export function aaveV38PairState(d, c, account) {
  return {
    ruleset: AAVE_RULESET_V3_8, totalDebtBase: account.totalDebtBase, hf: account.healthFactor,
    debt: { unit: d.r.unit, price: d.r.price, userDebt: d.amount },
    collateral: {
      unit: c.r.unit, price: c.r.price, userBalance: c.amount, bonus: c.bonus, protocolFeeBps: c.r.cfg.liquidationProtocolFee,
      liquidity: { virtualBalance: c.r.virtualBalance, underlyingBalance: c.r.underlyingBalance, sameReserve: c.r.asset === d.r.asset },
    },
  };
}

/**
 * The (debt, collateral) pair and request with the largest oracle-valued net (aaveV38OracleNet) that Aave v3.8 would
 * ACTUALLY execute (bestAaveV38Request per pair; every limit — close factor, collateral limit, dust, Pool flash
 * capacity, the collateral reserve's underlying payout — is read from aaveV38Executed's outputs, never applied to
 * the request). Gas is the same base amount for every pair and does not rank. Every comparison, inside a pair and
 * across pairs, is compareAaveChoices: higher net, then smaller actual repayment, then the LARGER request, then the
 * debt reserve's and then the collateral reserve's index in getReservesList() at the pin (`reserve.index`; the result
 * does not depend on the order `market.reserves` is iterated in). A pair whose debt reserve cannot be flash-borrowed
 * from the Pool (FLASHLOAN_ENABLED bit 63 off, or zero capacity) is not a plan; when no pair has a plan the candidate
 * is refused with the first code that applied, in the order FLASHLOAN_DISABLED, FLASHLOAN_NO_CAPACITY,
 * FLASHLOAN_CAPACITY_SHORT, COLLATERAL_LIQUIDITY_SHORT, MUST_NOT_LEAVE_DUST, ORACLE_NET_NOT_POSITIVE
 * (NO_LIQUIDATABLE_PAIR when no open pair has a bonus above 100 %). Bonus: the user's eMode
 * bonus when the collateral is on that category's collateral bitmap, else the reserve's (LiquidationLogic.sol:226-238).
 * account: { totalDebtBase, healthFactor } of the same pinned block. -> { debt, collateral, debtToCover (the request),
 * actualDebtRepaid, collateralReceived, protocolFee, bonusBase, netBase, closeFactorBps, maxLiquidatableDebt }
 */
export function selectAaveV3Pair({ market, user, account }) {
  const em = user.eMode === 0n ? null : market.eModes.get(Number(user.eMode)) ?? null;
  if (user.eMode !== 0n && !em) throw refuse("EMODE_UNKNOWN", `eMode ${user.eMode} is not in the catalog`);
  const debts = [];
  const colls = [];
  market.reserves.forEach((r, i) => {
    if (!Number.isInteger(r.index) || typeof r.virtualBalance !== "bigint" || typeof r.underlyingBalance !== "bigint") throw refuse("SIZING_FIELD_MISSING", `reserve ${r.asset} has no pinned index / payout state`);
    const { coll, debt } = user.balances[i];
    const borrowing = ((user.config >> (2n * r.id)) & 1n) === 1n && debt > 0n; // UserConfiguration.sol:80-104
    const collateral = ((user.config >> (2n * r.id + 1n)) & 1n) === 1n && coll > 0n;
    if ((borrowing || collateral) && r.problem) throw refuse(r.problem, `reserve ${r.asset}`);
    if (!r.open) return;
    if (borrowing) debts.push({ r, amount: debt });
    if (collateral) colls.push({ r, amount: coll, bonus: em && ((em.bitmap >> r.id) & 1n) === 1n ? em.bonus : r.cfg.liquidationBonus });
  });
  let best = null;
  const blocked = new Set();
  for (const d of debts) {
    for (const c of colls) {
      if (c.bonus <= BPS) continue;
      if (!d.r.flash.enabled) { blocked.add("FLASHLOAN_DISABLED"); continue; }
      if (d.r.flash.capacity === 0n) { blocked.add("FLASHLOAN_NO_CAPACITY"); continue; }
      const p = aaveV38PairState(d, c, account);
      const found = bestAaveV38Request(p, { capacity: d.r.flash.capacity, premiumBps: market.premium, atLeast: best?.netBase ?? 1n, debtIndex: d.r.index, collateralIndex: c.r.index });
      const b = found.best;
      if (!b) { blocked.add(found.blocked); continue; }
      if (!best || compareAaveChoices(b.choice, best.choice) < 0) {
        best = {
          debt: d, collateral: c, debtToCover: b.request, actualDebtRepaid: b.e.actualDebtRepaid, collateralReceived: b.e.collateralReceived, protocolFee: b.e.protocolFee,
          bonusBase: b.bonusBase, netBase: b.netBase, closeFactorBps: b.e.closeFactorBps, maxLiquidatableDebt: b.e.maxLiquidatableDebt, choice: b.choice,
        };
      }
    }
  }
  if (!best) {
    for (const code of ["FLASHLOAN_DISABLED", "FLASHLOAN_NO_CAPACITY", "FLASHLOAN_CAPACITY_SHORT", "COLLATERAL_LIQUIDITY_SHORT", "MUST_NOT_LEAVE_DUST", "ORACLE_NET_NOT_POSITIVE"]) {
      if (blocked.has(code)) throw refuse(code, "no (debt, collateral) pair has an executable Pool flash-loan liquidation");
    }
    throw refuse("NO_LIQUIDATABLE_PAIR", "no open (debt, collateral) pair with a bonus above 100%");
  }
  return best;
}

/**
 * Gas in debt units, rounded UP once over the exact ratio: gasUnits * gasPriceWei * wethPrice * debtUnit /
 * (1e18 * debtPrice). (Rounding debtUnitsPerEth to an integer first and then up understates it: 3000.00000050 $/ETH
 * at 1e15 wei of gas is 3,000,000.0005 USDC units -> 3,000,001, not 3,000,000.) debtUnitsPerEth itself is rounded
 * UP, so any wei figure derived from it (profit / debtUnitsPerEth) rounds DOWN.
 */
export function aaveV3GasCostDebt({ wethPrice, debtPrice, debtUnit, gasUnits, gasPriceWei }) {
  if (wethPrice <= 0n) throw refuse("WETH_PRICE_ZERO", "the oracle prices WETH at 0");
  if (debtPrice <= 0n) throw refuse("ORACLE_PRICE_ZERO", "debt asset price is 0");
  return {
    gasCostDebt: ceilDiv(gasUnits * gasPriceWei * wethPrice * debtUnit, 10n ** 18n * debtPrice),
    debtUnitsPerEth: ceilDiv(wethPrice * debtUnit, debtPrice),
  };
}

/** sizeEvmFlashloanLiquidation on the selected pair -> the status-only record (no signer plan). */
export function planAaveV3Candidate({ market, pair, account, gasPriceWei, eMode }) {
  const { debt: d, collateral: c } = pair;
  if (!d.r.flash?.enabled) throw refuse("FLASHLOAN_DISABLED", `the Pool flash loan of ${d.r.asset} is disabled, paused or inactive at the pinned block`);
  // 1 ETH (gas is paid in ETH; WETH's oracle price is per 1e18 wei) in debt units, and the gas cost, both rounded UP
  const { gasCostDebt, debtUnitsPerEth } = aaveV3GasCostDebt({ wethPrice: market.wethPrice, debtPrice: d.r.price, debtUnit: d.r.unit, gasUnits: AAVE_V3_LIQUIDATION_GAS_UNITS, gasPriceWei });
  const res = sizeEvmFlashloanLiquidation({
    ruleset: AAVE_RULESET_V3_8, totalDebtBase: account.totalDebtBase, healthFactorE18: account.healthFactor,
    debt: { decimals: d.r.cfg.decimals, priceBase: d.r.price, userDebt: d.amount },
    collateral: {
      decimals: c.r.cfg.decimals, priceBase: c.r.price, userBalance: c.amount, liquidationBonusBps: c.bonus, protocolFeeBps: c.r.cfg.liquidationProtocolFee,
      liquidity: { virtualBalance: c.r.virtualBalance, underlyingBalance: c.r.underlyingBalance, sameReserve: c.r.asset === d.r.asset },
    },
    lenders: [{ id: "AAVE_V3", feeBps: market.premium, capacity: d.r.flash.capacity }], seedDebtToCover: [pair.debtToCover],
    pools: [{ kind: "V2", id: "ORACLE_MARK", reserveIn: c.r.unit * d.r.price * ORACLE_MARK_DEPTH, reserveOut: d.r.unit * c.r.price * ORACLE_MARK_DEPTH, feeBps: 0n }],
    debtUnitsPerEth, gasUnits: AAVE_V3_LIQUIDATION_GAS_UNITS, gasPriceWei, gasCostDebt,
  });
  const w = res.plan ?? res.candidates.find((x) => x.feasible) ?? null;
  return {
    status: "SIZED", profitableAtOracleMark: res.profitable, reason: res.reason, debtAsset: d.r.asset, collateralAsset: c.r.asset, eModeCategory: eMode,
    liquidationBonusBps: c.bonus, liquidationProtocolFeeBps: c.r.cfg.liquidationProtocolFee, closeFactorBps: res.closeFactorBps,
    maxLiquidatableDebt: res.maxLiquidatableDebt, userDebt: d.amount, userCollateral: c.amount, pairBonusBase: pair.bonusBase, pairNetBase: pair.netBase,
    pairDebtToCover: pair.debtToCover, pairActualDebtRepaid: pair.actualDebtRepaid, debtUnitsPerEth,
    plan: w && {
      lender: w.lender, flashFeeBps: w.feeBps, debtToCover: w.debtToCover, borrowAmount: w.borrowAmount, collateralSeized: w.collateralSeized,
      protocolFee: w.protocolFee, flashFee: w.flashFee, gasCostDebt: w.gasCostDebt, netProfitDebt: w.netProfitDebt,
      grossBonusBase: (w.collateralSeized * c.r.price) / c.r.unit - ceilDiv(w.borrowAmount * d.r.price, d.r.unit),
      swapLeg: { model: "ORACLE_MARK", sell: c.r.asset, amountIn: w.collateralSeized, buy: d.r.asset, breakevenOut: w.borrowAmount + w.flashFee + w.gasCostDebt, oracleMarkOut: w.swapOut },
    },
  };
}

/**
 * Per-chain sizer the borrower scan calls with its open quorum: ({ quorum, chainId, deployment, candidates }) ->
 * { results (one per candidate, same order), timing: { sizingMs, sizingRounds } }. Never throws.
 */
export function createAaveV3Sizer({ clock = () => performance.now() } = {}) {
  const catalogs = new Map();
  const asRefusal = (e) => ({ status: e?.code ?? "SIZING_ERROR", error: errText(e, 160) });
  return async ({ quorum, chainId, deployment, candidates }) => {
    const list = candidates.slice(0, MAX_SIZED_CANDIDATES);
    const t0 = clock();
    let rounds = 1;
    let results;
    try {
      let catalog = catalogs.get(chainId);
      if (!catalog) {
        catalog = await loadAaveV3Catalog({ quorum, chainId, deployment });
        catalogs.set(chainId, catalog);
        rounds += 2;
      }
      const { market, users } = await readAaveV3SizingInputs({ quorum, chainId, deployment, catalog, borrowers: list.map((c) => c.borrower) });
      results = list.map((c, i) => {
        try {
          if (users[i].error) throw users[i].error;
          const account = { totalDebtBase: c.totalDebtBase, healthFactor: c.healthFactor };
          const pair = selectAaveV3Pair({ market, user: users[i], account });
          return planAaveV3Candidate({ market, pair, account, gasPriceWei: quorum.head.baseFeePerGas, eMode: users[i].eMode });
        } catch (e) {
          if (e?.code === "EMODE_UNKNOWN") catalogs.delete(chainId); // a new category: re-read the catalog next cycle
          return asRefusal(e);
        }
      });
    } catch (e) {
      if (e?.code === "AAVE_CATALOG_CHANGED" || e?.code === "AAVE_WIRING_CHANGED") catalogs.delete(chainId);
      results = list.map(() => asRefusal(e));
    }
    return { results: [...results, ...candidates.slice(list.length).map(() => ({ status: "NOT_SIZED_CAP" }))], timing: { sizingMs: clock() - t0, sizingRounds: rounds } };
  };
}

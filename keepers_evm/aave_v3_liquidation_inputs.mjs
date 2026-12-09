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
 *           bitmap / grace period / virtual balance, per eMode its bonus + collateral bitmap) and, concurrently, one
 *           callMany per candidate (user config bitmap, eMode, aToken + variable debt balanceOf on every reserve)
 *   SELECT  per candidate the (debt, collateral) pair with the largest oracle-valued bonus at the v3.8 close factor
 *   PLAN    sizeEvmFlashloanLiquidation(ruleset AAVE_V3_8): lender = the Pool's own flashloan (capacity = the debt
 *           reserve's virtual balance, fee = FLASHLOAN_PREMIUM_TOTAL); the swap is an ORACLE_MARK valuation only
 *           (zero-fee, negligible-impact pool at oracle prices): `swapLeg.breakevenOut` is what a real swap of
 *           `amountIn` must return. Swap pools, gas estimate and a signer plan are PR 3.
 * Failure modes: a shared read that fails or disagrees refuses every candidate of that chain with its code; a
 * candidate's own read failing or disagreeing refuses only that candidate (SIZING_STATE_MISMATCH, SCAN_QUORUM_UNMET,
 * ...). A used reserve with oracle price 0 (ORACLE_PRICE_ZERO) or bitmap decimals != token decimals
 * (RESERVE_DECIMALS_MISMATCH), an unknown eMode (EMODE_UNKNOWN) or no liquidatable pair refuse that candidate.
 */
import { SafetyError, defineFn, errText } from "../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { AAVE_RULESET_V3_8, BPS, aaveCloseFactor, aaveLiquidationOutcome, sizeEvmFlashloanLiquidation } from "./flashloan_cascade_planner.mjs";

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

/** The shared reads (pinned market state). Throws its code for every candidate on any failure. */
function parseMarket(w, catalog, v, blockTs) {
  const assets = w.check(v);
  if (assets.length !== catalog.reserves.length || assets.some((a, i) => a !== catalog.reserves[i].asset)) throw refuse("AAVE_CATALOG_CHANGED", "reserve list changed since the catalog was read");
  const [[baseUnit], [prices], [premium]] = v.slice(5, 8);
  if (baseUnit !== AAVE_BASE_CURRENCY_UNIT) throw refuse("ORACLE_BASE_UNIT_UNSUPPORTED", `BASE_CURRENCY_UNIT ${baseUnit}`);
  if (prices.length !== assets.length) throw refuse("ORACLE_PRICES_LENGTH_MISMATCH", `${prices.length} prices for ${assets.length} reserves`);
  const reserves = catalog.reserves.map((r, i) => {
    const [rd, [grace], [virtualBalance]] = v.slice(8 + 3 * i, 11 + 3 * i);
    if (rd[7] !== r.id || rd[8] !== r.aToken || rd[10] !== r.vDebt) throw refuse("AAVE_CATALOG_CHANGED", `reserve ${r.asset} tokens or id changed`);
    const cfg = decodeReserveConfiguration(rd[0]);
    const problem = prices[i] === 0n ? "ORACLE_PRICE_ZERO" : r.tokenDecimals !== cfg.decimals ? "RESERVE_DECIMALS_MISMATCH" : null;
    // ValidationLogic.sol:263-279 (feat/V3.8): both reserves active, not paused, grace period ended (< block.timestamp)
    return { ...r, cfg, price: prices[i], unit: 10n ** cfg.decimals, open: cfg.active && !cfg.paused && grace < blockTs, problem, virtualBalance };
  });
  const at = 8 + 3 * reserves.length;
  const eModes = new Map(catalog.eModes.map((id, k) => [id, { lt: v[at + 2 * k][1], bonus: v[at + 2 * k][2], bitmap: v[at + 2 * k + 1][0] }]));
  return { reserves, premium, eModes, wethPrice: prices[assets.indexOf(w.per.weth)] };
}

/**
 * ONE parallel round per provider: the shared callMany and every candidate's callMany in flight together.
 * -> { market, users: [{ config, eMode, balances: [{ coll, debt }] } | { error }] }; throws the shared failure.
 */
export async function readAaveV3SizingInputs({ quorum, chainId, deployment, catalog, borrowers }) {
  const w = wiring(chainId, deployment);
  const R = catalog.reserves;
  const shared = [...w.calls, { target: w.per.oracle, fn: FN.baseUnit }, { target: w.per.oracle, fn: FN.prices, args: [R.map((r) => r.asset)] }, { target: w.pool, fn: FN.premium },
    ...R.flatMap((r) => [{ target: w.pool, fn: FN.reserveData, args: [r.asset] }, { target: w.pool, fn: FN.grace, args: [r.asset] }, { target: w.pool, fn: FN.virtualBalance, args: [r.asset] }]),
    ...catalog.eModes.flatMap((id) => [{ target: w.pool, fn: FN.eModeConfig, args: [BigInt(id)] }, { target: w.pool, fn: FN.eModeBitmap, args: [BigInt(id)] }])];
  const perUser = (u) => [{ target: w.pool, fn: FN.userConfig, args: [u] }, { target: w.pool, fn: FN.userEMode, args: [u] }, ...R.flatMap((r) => [{ target: r.aToken, fn: FN.balanceOf, args: [u] }, { target: r.vDebt, fn: FN.balanceOf, args: [u] }])];
  const [s, ...us] = await Promise.allSettled([quorum.callMany(shared, opts), ...borrowers.map((u) => quorum.callMany(perUser(u), opts))]);
  if (s.status === "rejected") throw s.reason;
  const market = parseMarket(w, catalog, valuesOf(s.value), quorum.head.timestampS);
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

/**
 * The (debt, collateral) pair with the largest bonus value in base currency (oracle prices) when liquidating the
 * v3.8 maximum (planner AAVE_V3_8 close factor and rounding); ties -> debt asset, then collateral asset, ascending.
 * Bonus: the user's eMode bonus when the collateral is on that category's collateral bitmap, else the reserve's
 * (LiquidationLogic.sol:226-238, feat/V3.8). account: { totalDebtBase, healthFactor } of the same pinned block.
 */
export function selectAaveV3Pair({ market, user, account }) {
  const em = user.eMode === 0n ? null : market.eModes.get(Number(user.eMode)) ?? null;
  if (user.eMode !== 0n && !em) throw refuse("EMODE_UNKNOWN", `eMode ${user.eMode} is not in the catalog`);
  const debts = [];
  const colls = [];
  market.reserves.forEach((r, i) => {
    const { coll, debt } = user.balances[i];
    const borrowing = ((user.config >> (2n * r.id)) & 1n) === 1n && debt > 0n; // UserConfiguration.sol:80-104
    const collateral = ((user.config >> (2n * r.id + 1n)) & 1n) === 1n && coll > 0n;
    if ((borrowing || collateral) && r.problem) throw refuse(r.problem, `reserve ${r.asset}`);
    if (!r.open) return;
    if (borrowing) debts.push({ r, amount: debt });
    if (collateral) colls.push({ r, amount: coll, bonus: em && ((em.bitmap >> r.id) & 1n) === 1n ? em.bonus : r.cfg.liquidationBonus });
  });
  let best = null;
  for (const d of debts) {
    for (const c of colls) {
      if (c.bonus <= BPS) continue;
      const p = {
        ruleset: AAVE_RULESET_V3_8, totalDebtBase: account.totalDebtBase, hf: account.healthFactor,
        debt: { unit: d.r.unit, price: d.r.price, userDebt: d.amount },
        collateral: { unit: c.r.unit, price: c.r.price, userBalance: c.amount, bonus: c.bonus, protocolFeeBps: c.r.cfg.liquidationProtocolFee },
      };
      const cf = aaveCloseFactor(p);
      const o = aaveLiquidationOutcome(p, cf.maxLiquidatableDebt, cf.maxLiquidatableDebt);
      const bonusBase = (o.collateralToLiquidator * c.r.price) / c.r.unit - ceilDiv(o.debtToCover * d.r.price, d.r.unit);
      if (!best || bonusBase > best.bonusBase) best = { debt: d, collateral: c, bonusBase, closeFactorBps: cf.closeFactorBps, maxLiquidatableDebt: cf.maxLiquidatableDebt };
    }
  }
  if (!best) throw refuse("NO_LIQUIDATABLE_PAIR", "no open (debt, collateral) pair with a bonus above 100%");
  return best;
}

/** sizeEvmFlashloanLiquidation on the selected pair -> the status-only record (no signer plan). */
export function planAaveV3Candidate({ market, pair, account, gasPriceWei, eMode }) {
  const { debt: d, collateral: c } = pair;
  const debtUnitsPerEth = (market.wethPrice * d.r.unit) / d.r.price; // WETH has 18 decimals: 1 ETH in debt units
  const res = sizeEvmFlashloanLiquidation({
    ruleset: AAVE_RULESET_V3_8, totalDebtBase: account.totalDebtBase, healthFactorE18: account.healthFactor,
    debt: { decimals: d.r.cfg.decimals, priceBase: d.r.price, userDebt: d.amount },
    collateral: { decimals: c.r.cfg.decimals, priceBase: c.r.price, userBalance: c.amount, liquidationBonusBps: c.bonus, protocolFeeBps: c.r.cfg.liquidationProtocolFee },
    lenders: [{ id: "AAVE_V3", feeBps: market.premium, capacity: d.r.virtualBalance }],
    pools: [{ kind: "V2", id: "ORACLE_MARK", reserveIn: c.r.unit * d.r.price * ORACLE_MARK_DEPTH, reserveOut: d.r.unit * c.r.price * ORACLE_MARK_DEPTH, feeBps: 0n }],
    debtUnitsPerEth, gasUnits: AAVE_V3_LIQUIDATION_GAS_UNITS, gasPriceWei,
  });
  const w = res.plan ?? res.candidates.find((x) => x.feasible) ?? null;
  return {
    status: "SIZED", profitableAtOracleMark: res.profitable, reason: res.reason, debtAsset: d.r.asset, collateralAsset: c.r.asset, eModeCategory: eMode,
    liquidationBonusBps: c.bonus, liquidationProtocolFeeBps: c.r.cfg.liquidationProtocolFee, closeFactorBps: res.closeFactorBps,
    maxLiquidatableDebt: res.maxLiquidatableDebt, userDebt: d.amount, userCollateral: c.amount, pairBonusBase: pair.bonusBase, debtUnitsPerEth,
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

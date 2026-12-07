/**
 * Euler V2 EVC `batch()` multi-collateral / multi-sub-account liquidation scanner (Wave 17-G, Lane A, DRY-RUN ONLY).
 *
 * Math spec (mirrors apex/firepit_preliq_evc_engine.py `evaluate_euler_evc_liquidation`, in exact BigInt):
 *   sub-account(owner, id) = owner XOR id for id in 0..255 (one EOA controls 256 virtual accounts; same 19-byte prefix)
 *   HF        = sum_i(collateral_i * liquidationLTV_i) / liability
 *   discount  = min(1 - HF, maxDiscount)   for HF < 1, else 0   (Euler V2 EVK: discountFactor = HF, floored at
 *               1 - maxLiquidationDiscount; Wave 58 fix of the former maxDiscount * (1 - HF), 6.7x low at a 15 % cap)
 *   cool-off  = chain_time - lastAccountStatusCheck >= coolOffTime     (chain clock vs chain clock; never the PC clock)
 *   seize s for repay r:  s = r / (1 - discount), capped by the collateral's market value
 *   multi-collateral: legs are filled cheapest-unwind first; a leg whose own net (gross - DEX cost - unwind gas)
 *   is not positive is dropped, so extra collaterals are only touched when each one pays for itself.
 *   batch = enableController + enableCollateral + liquidate (+ redeem + swap per leg) + repay + disableController,
 *   one EVC.batch with 0 bp flash cost (deferred liquidity checks).
 *   post-check (accountLiquidity > 0 on the liquidator sub-account at batch end): the unwind proceeds must clear the
 *   assumed liability and still leave a strictly positive surplus, else the whole batch would revert.
 *
 * Nothing here signs or sends a transaction.
 */
import {
  BPS, WAD, SafetyError, reqAddress, reqBig, reqBps, reqId, reqInt, reqPos, mulDivCeil,
  getHead, callMany, openScanQuorum, defineFn, parseDecimalToScaled, readJsonFile, splitList, parseFlag01, toQuantity,
} from "./rpc_and_safety.mjs";

export const VERTICAL = "euler_evc_batch_liquidation";
export const ACTION_EXECUTE = "EXECUTE";
export const ACTION_SKIP = "SKIP";
export const EVC_MIN_SUB_ACCOUNT_ID = 0;
export const EVC_MAX_SUB_ACCOUNT_ID = 255;
export const MAX_COLLATERALS = 16;
const LTV_SCALE = 10_000n; // Euler V2 stores LTVs and discounts as uint16 in 1e4

export const EULER_DEFAULTS = Object.freeze({
  minNetProfitUsdMicro: 5_000_000n,
  maxTelemetryAgeMs: 15_000,
});

// ABI surface (verify against the deployed contracts on the first dry-run before trusting a live read).
export const ABI = Object.freeze({
  getControllers: defineFn("getControllers(address)", ["address"], ["address[]"]),
  lastStatusCheck: defineFn("getLastAccountStatusCheckTimestamp(address)", ["address"], ["uint256"]),
  accountLiquidityFull: defineFn("accountLiquidityFull(address,bool)", ["address", "bool"], ["address[]", "uint256[]", "uint256"]),
  maxLiquidationDiscount: defineFn("maxLiquidationDiscount()", [], ["uint16"]),
  coolOffTime: defineFn("liquidationCoolOffTime()", [], ["uint16"]),
  ltvLiquidation: defineFn("LTVLiquidation(address)", ["address"], ["uint16"]),
  // EVK view: (maxRepay liability assets, maxYield collateral shares) for liquidator/violator/collateral
  checkLiquidation: defineFn("checkLiquidation(address,address,address)", ["address", "address", "address"], ["uint256", "uint256"]),
});

/** Exact Euler V2 reverse-Dutch discount in WAD: `min(1 - HF, maxDiscount)` (0 when HF >= 1). Pure BigInt. */
export function eulerReverseDutchDiscountWad(hfWad, maxDiscountWad) {
  if (typeof hfWad !== "bigint" || typeof maxDiscountWad !== "bigint" || hfWad < 0n || maxDiscountWad < 0n) {
    throw new SafetyError("INVALID_INPUT", "hfWad and maxDiscountWad must be non-negative BigInts");
  }
  if (hfWad >= WAD) return 0n;
  const oneMinusHf = WAD - hfWad;
  return oneMinusHf < maxDiscountWad ? oneMinusHf : maxDiscountWad;
}

/**
 * Read-only `checkLiquidation(liquidator, violator, collateral)` on the controller vault (only when an RPC is
 * present). Returns `{ ok, maxRepay, maxYield }`; `maxRepay === 0n` means the vault itself says "not liquidatable"
 * (healthy, cool-off still active, or collateral not enabled). Never throws.
 */
export async function readEulerCheckLiquidation(rpc, { vault, liquidator, violator, collateral, blockTag = "latest" } = {}) {
  try {
    const [res] = await callMany(rpc, [{ target: reqAddress("vault", vault), fn: ABI.checkLiquidation, args: [reqAddress("liquidator", liquidator), reqAddress("violator", violator), reqAddress("collateral", collateral)] }], { blockTag });
    if (!res?.ok) return { ok: false, reason: "CHECK_LIQUIDATION_REVERTED", maxRepay: null, maxYield: null };
    const [maxRepay, maxYield] = res.value;
    return { ok: true, reason: null, maxRepay, maxYield };
  } catch (err) {
    return { ok: false, reason: "CHECK_LIQUIDATION_UNAVAILABLE", maxRepay: null, maxYield: null };
  }
}

// ---------------------------------------------------------------------------------------------------------------
// EVC virtual sub-accounts
// ---------------------------------------------------------------------------------------------------------------
export function deriveEvcSubAccount(owner, subAccountId) {
  const o = reqAddress("owner", owner);
  reqInt("subAccountId", subAccountId, { min: EVC_MIN_SUB_ACCOUNT_ID, max: EVC_MAX_SUB_ACCOUNT_ID });
  return `0x${(BigInt(o) ^ BigInt(subAccountId)).toString(16).padStart(40, "0")}`;
}
/** The 19-byte address prefix: every sub-account of one owner shares it (EVC's owner-of-account rule). */
export function evcAddressPrefix(address) {
  return BigInt(reqAddress("address", address)) >> 8n;
}
export function enumerateSubAccounts(owner) {
  return Array.from({ length: 256 }, (_, id) => ({ id, address: deriveEvcSubAccount(owner, id) }));
}

// ---------------------------------------------------------------------------------------------------------------
// Pure core
// ---------------------------------------------------------------------------------------------------------------
function normalizeCollateral(c, i) {
  if (!c || typeof c !== "object") throw new SafetyError("INVALID_INPUT", `collaterals[${i}] must be an object`);
  const swap = reqBps(`collaterals[${i}].dexSwapFeeBps`, c.dexSwapFeeBps);
  const slip = reqBps(`collaterals[${i}].dexSlippageBps`, c.dexSlippageBps);
  if (swap + slip >= BPS) throw new SafetyError("INVALID_INPUT", "swap + slippage bps must be < 10000");
  return {
    vault: reqAddress(`collaterals[${i}].vault`, c.vault),
    rawValueUsdMicro: reqBig(`collaterals[${i}].rawValueUsdMicro`, c.rawValueUsdMicro),
    liquidationLtvWad: reqBig(`collaterals[${i}].liquidationLtvWad`, c.liquidationLtvWad, { min: 1n, max: WAD - 1n }),
    dexSwapFeeBps: swap,
    dexSlippageBps: slip,
    unwindGasUsdMicro: reqBig(`collaterals[${i}].unwindGasUsdMicro`, c.unwindGasUsdMicro),
  };
}

/**
 * A scanned Euler opportunity's id: the chain, 80 bits of the liability vault and the FULL violator address. The 256 EVC
 * sub-accounts of one owner share their first 19 bytes, so an id built from an address prefix collides across them and
 * one reverting sub-account would cool down its healthy siblings (PR #738 review). Always within reqId's 96 characters.
 */
export function eulerOpportunityId(chain, vault, account) {
  return `euler:${String(chain).toLowerCase().slice(0, 24)}:${String(vault).slice(2, 22).toLowerCase()}:${String(account).slice(2).toLowerCase()}`;
}

export function normalizeEulerOpportunity(o) {
  if (!o || typeof o !== "object") throw new SafetyError("INVALID_INPUT", "opportunity must be an object");
  if (!Array.isArray(o.collaterals) || o.collaterals.length > MAX_COLLATERALS) throw new SafetyError("INVALID_INPUT", `collaterals must be an array of at most ${MAX_COLLATERALS}`);
  const owner = reqAddress("owner", o.owner);
  const subAccountId = reqInt("subAccountId", o.subAccountId, { min: EVC_MIN_SUB_ACCOUNT_ID, max: EVC_MAX_SUB_ACCOUNT_ID });
  const violator = deriveEvcSubAccount(owner, subAccountId);
  if (o.violator !== undefined && reqAddress("violator", o.violator) !== violator) throw new SafetyError("INVALID_INPUT", "violator is not owner XOR subAccountId");
  const collaterals = o.collaterals.map(normalizeCollateral);
  if (new Set(collaterals.map((c) => c.vault)).size !== collaterals.length) throw new SafetyError("INVALID_INPUT", "duplicate collateral vault");
  const flash = reqBps("evcBatchFlashFeeBps", o.evcBatchFlashFeeBps ?? 0n);
  return {
    opportunityId: reqId("opportunityId", o.opportunityId),
    chain: reqId("chain", String(o.chain).toLowerCase()),
    vault: reqAddress("vault", o.vault),
    owner,
    subAccountId,
    violator,
    liquidatorOwner: o.liquidatorOwner == null ? null : reqAddress("liquidatorOwner", o.liquidatorOwner),
    liquidatorSubAccountId: reqInt("liquidatorSubAccountId", o.liquidatorSubAccountId ?? 255, { min: 0, max: 255 }),
    liabilityUsdMicro: reqPos("liabilityUsdMicro", o.liabilityUsdMicro),
    collaterals,
    maxDiscountWad: reqBig("maxDiscountWad", o.maxDiscountWad, { min: 1n, max: WAD - 1n }),
    closeFactorWad: reqBig("closeFactorWad", o.closeFactorWad ?? WAD, { min: 1n, max: WAD }),
    coolOffS: reqBig("coolOffS", o.coolOffS, { max: 10n ** 9n }),
    lastStatusCheckS: reqBig("lastStatusCheckS", o.lastStatusCheckS, { max: 10n ** 12n }),
    evalClockS: reqPos("evalClockS", o.evalClockS, 10n ** 12n),
    batchBaseGasUsdMicro: reqBig("batchBaseGasUsdMicro", o.batchBaseGasUsdMicro),
    evcBatchFlashFeeBps: flash,
    timestampMs: reqInt("timestampMs", o.timestampMs, { min: 0, max: 253_402_300_799_999 }),
  };
}

export function normalizeEulerCfg(c = EULER_DEFAULTS) {
  return {
    minNetProfitUsdMicro: reqPos("minNetProfitUsdMicro", c.minNetProfitUsdMicro ?? EULER_DEFAULTS.minNetProfitUsdMicro),
    maxTelemetryAgeMs: reqInt("maxTelemetryAgeMs", c.maxTelemetryAgeMs ?? EULER_DEFAULTS.maxTelemetryAgeMs, { min: 0 }),
  };
}

const cmpAsc = (a, b) => (a === b ? 0 : a < b ? -1 : 1);

/**
 * Evaluate one violator across all its collaterals: health factor, reverse-Dutch discount, cool-off gate, the
 * cheapest-first multi-collateral leg allocation, exact BigInt payout minus batch gas, and the liquidator post-check.
 */
export function evaluateEulerBatchLiquidation(rawOpp, rawCfg = EULER_DEFAULTS, nowMs = null) {
  const opp = normalizeEulerOpportunity(rawOpp);
  const cfg = normalizeEulerCfg(rawCfg);
  const staleness = nowMs == null ? null : opp.timestampMs > nowMs ? "FUTURE_TELEMETRY" : nowMs - opp.timestampMs > cfg.maxTelemetryAgeMs ? "STALE_TELEMETRY" : null;

  const adjusted = opp.collaterals.map((c) => (c.rawValueUsdMicro * c.liquidationLtvWad) / WAD);
  const adjTotal = adjusted.reduce((s, v) => s + v, 0n);
  const hfWad = (adjTotal * WAD) / opp.liabilityUsdMicro;
  const discountWad = eulerReverseDutchDiscountWad(hfWad, opp.maxDiscountWad);

  const coolOffFuture = opp.lastStatusCheckS > opp.evalClockS;
  const elapsedS = coolOffFuture ? 0n : opp.evalClockS - opp.lastStatusCheckS;
  const coolOffCleared = !coolOffFuture && elapsedS >= opp.coolOffS;

  // cheapest-unwind-first multi-collateral allocation
  const maxRepay = (opp.liabilityUsdMicro * opp.closeFactorWad) / WAD;
  let remaining = maxRepay;
  const order = opp.collaterals.map((c, i) => ({ c, i })).sort((a, b) =>
    cmpAsc(a.c.dexSwapFeeBps + a.c.dexSlippageBps, b.c.dexSwapFeeBps + b.c.dexSlippageBps) || cmpAsc(b.c.rawValueUsdMicro, a.c.rawValueUsdMicro) || cmpAsc(a.c.vault, b.c.vault));
  const allLegs = [];
  if (hfWad < WAD && discountWad < WAD) {
    for (const { c, i } of order) {
      if (remaining <= 0n) break;
      const needSeize = mulDivCeil(remaining, WAD, WAD - discountWad);
      const seized = needSeize < c.rawValueUsdMicro ? needSeize : c.rawValueUsdMicro;
      if (seized <= 0n) continue;
      let repay = mulDivCeil(seized, WAD - discountWad, WAD);
      if (repay > remaining) repay = remaining;
      remaining -= repay;
      const dex = mulDivCeil(seized, c.dexSwapFeeBps + c.dexSlippageBps, BPS);
      allLegs.push({
        collateralVault: c.vault,
        collateralIndex: i,
        seizedUsdMicro: seized,
        repayUsdMicro: repay,
        grossUsdMicro: seized - repay,
        dexCostUsdMicro: dex,
        unwindGasUsdMicro: c.unwindGasUsdMicro,
        netUsdMicro: seized - repay - dex - c.unwindGasUsdMicro,
      });
    }
  }
  const legs = allLegs.filter((l) => l.netUsdMicro > 0n); // an unprofitable leg is never touched
  const sum = (f) => legs.reduce((s, l) => s + f(l), 0n);
  const repayTotal = sum((l) => l.repayUsdMicro);
  const seizedTotal = sum((l) => l.seizedUsdMicro);
  const dexTotal = sum((l) => l.dexCostUsdMicro);
  const unwindGasTotal = sum((l) => l.unwindGasUsdMicro);
  const flashFee = mulDivCeil(repayTotal, opp.evcBatchFlashFeeBps, BPS);
  const gross = seizedTotal - repayTotal;
  const gas = opp.batchBaseGasUsdMicro + unwindGasTotal;
  const totalCost = dexTotal + flashFee + gas;
  const net = gross - totalCost;

  // liquidator sub-account post-check: unwind proceeds must clear the assumed liability with a strictly positive surplus
  const proceeds = seizedTotal - dexTotal;
  const liquidatorLiquidity = proceeds - repayTotal - flashFee;
  const postCheck = { pass: legs.length > 0 && liquidatorLiquidity > 0n, accountLiquidityUsdMicro: liquidatorLiquidity, residualLiabilityUsdMicro: liquidatorLiquidity < 0n ? -liquidatorLiquidity : 0n };

  // Optional on-chain `checkLiquidation` evidence per collateral vault (only when an RPC read was performed):
  // a leg whose vault reports maxRepay == 0 (or whose read failed) can never execute.
  const onChain = rawOpp?.checkLiquidation && typeof rawOpp.checkLiquidation === "object" ? rawOpp.checkLiquidation : null;
  let onChainBlock = null;
  if (onChain) {
    for (const l of legs) {
      const ev = onChain[l.collateralVault] ?? onChain[String(l.collateralVault).toLowerCase()];
      if (!ev || ev.ok !== true || typeof ev.maxRepay !== "bigint") { onChainBlock = "CHECK_LIQUIDATION_UNVERIFIED"; break; }
      if (ev.maxRepay === 0n) { onChainBlock = "CHECK_LIQUIDATION_NOT_LIQUIDATABLE"; break; }
    }
  }

  let skipReason = staleness;
  if (skipReason === null) {
    if (opp.collaterals.length === 0 || adjTotal === 0n) skipReason = "ZERO_COLLATERAL_BAD_DEBT";
    else if (hfWad >= WAD) skipReason = "ACCOUNT_HEALTHY_HF_GE_1";
    else if (coolOffFuture) skipReason = "FUTURE_STATUS_CHECK_TIMESTAMP";
    else if (!coolOffCleared) skipReason = "LIQUIDATION_COOL_OFF_ACTIVE";
    else if (legs.length === 0) skipReason = "REVERSE_DUTCH_DISCOUNT_BELOW_COSTS";
    else if (!postCheck.pass) skipReason = "POST_CHECK_FAILED_LIQUIDATOR_UNDERWATER";
    else if (net <= 0n) skipReason = "REVERSE_DUTCH_DISCOUNT_BELOW_COSTS";
    else if (net < cfg.minNetProfitUsdMicro) skipReason = "BELOW_MIN_NET_PROFIT_HURDLE";
    else if (onChainBlock) skipReason = onChainBlock;
  }
  const executable = skipReason === null;
  return {
    vertical: VERTICAL,
    opportunityId: opp.opportunityId,
    chain: opp.chain,
    vault: opp.vault,
    owner: opp.owner,
    subAccountId: opp.subAccountId,
    violator: opp.violator,
    isNonZeroSubAccount: opp.subAccountId !== 0,
    liquidatorOwner: opp.liquidatorOwner,
    liquidatorSubAccountId: opp.liquidatorSubAccountId,
    action: executable ? ACTION_EXECUTE : ACTION_SKIP,
    executable,
    skipReason,
    zeroCollateralRequired: true,
    evcBatchZeroBpDeferredLiquidity: opp.evcBatchFlashFeeBps === 0n,
    healthFactorWad: hfWad,
    maxDiscountWad: opp.maxDiscountWad,
    reverseDutchDiscountWad: discountWad,
    reverseDutchDiscountBps: (discountWad * BPS) / WAD,
    liquidationCoolOffS: opp.coolOffS,
    coolOffElapsedS: elapsedS,
    coolOffRemainingS: coolOffCleared ? 0n : coolOffFuture ? opp.coolOffS : opp.coolOffS - elapsedS,
    coolOffCleared,
    collateralCount: opp.collaterals.length,
    legCount: legs.length,
    droppedLegCount: allLegs.length - legs.length,
    legs,
    repayUsdMicro: repayTotal,
    seizedCollateralUsdMicro: seizedTotal,
    grossProfitUsdMicro: gross,
    dexSwapCostUsdMicro: dexTotal,
    evcBatchFlashFeeUsdMicro: flashFee,
    gasCostUsdMicro: gas,
    totalCostUsdMicro: totalCost,
    rawNetProfitUsdMicro: net,
    // W68 round 5 (P2): before gas, still net of the DEX unwind and the flash fee (= net + gas): the live signer
    // deducts the landed gas itself, so it is handed this figure, never the after-gas net (gas charged twice)
    profitBeforeGasUsdMicro: net + gas,
    executableNetProfitUsdMicro: executable ? net : 0n,
    postCheck,
    telemetryTimestampMs: opp.timestampMs,
  };
}

/** Dry-run EVC.batch plan. dryRun is always true and there is no broadcast field to flip. */
export function simulateEulerBatch(result, cfg = EULER_DEFAULTS) {
  const c = normalizeEulerCfg(cfg);
  const liquidatorSub = result.liquidatorOwner ? deriveEvcSubAccount(result.liquidatorOwner, result.liquidatorSubAccountId) : null;
  const steps = [{ op: "EVC.enableController", account: liquidatorSub, vault: result.vault }];
  for (const leg of result.legs) steps.push({ op: "EVC.enableCollateral", account: liquidatorSub, vault: leg.collateralVault });
  for (const leg of result.legs) {
    steps.push({ op: "Vault.liquidate", vault: result.vault, violator: result.violator, collateral: leg.collateralVault, repayUsdMicro: leg.repayUsdMicro, seizedUsdMicro: leg.seizedUsdMicro });
    steps.push({ op: "CollateralVault.redeem", vault: leg.collateralVault, account: liquidatorSub });
    steps.push({ op: "swap_collateral_to_liability_asset", collateral: leg.collateralVault, dexCostUsdMicro: leg.dexCostUsdMicro });
  }
  steps.push({ op: "Vault.repay", vault: result.vault, account: liquidatorSub, repayUsdMicro: result.repayUsdMicro });
  steps.push({ op: "Vault.disableController", vault: result.vault, account: liquidatorSub });
  return {
    kind: "EULER_EVC_BATCH_PLAN",
    dryRun: true,
    broadcast: false,
    wouldExecute: result.executable && result.postCheck.pass && liquidatorSub !== null,
    opportunityId: result.opportunityId,
    chain: result.chain,
    vault: result.vault,
    owner: result.owner,
    subAccountId: result.subAccountId,
    violator: result.violator,
    liquidatorSubAccount: liquidatorSub,
    steps,
    postCheck: result.postCheck,
    minProfitUsdMicro: c.minNetProfitUsdMicro,
    expectedNetUsdMicro: result.rawNetProfitUsdMicro,
    expectedGrossUsdMicro: result.profitBeforeGasUsdMicro,
    deferredChecks: "EVC defers the account status check to the end of batch(); the liquidator sub-account must be healthy then",
  };
}

// ---------------------------------------------------------------------------------------------------------------
// Config + I/O collection
// ---------------------------------------------------------------------------------------------------------------
export function eulerConfigFromEnv(env = process.env) {
  return {
    enabled: parseFlag01("EULER_ENABLED", env.EULER_ENABLED, true),
    rpcUrls: splitList(env.EULER_RPC_URLS || env.HIDDEN_EDGES_RPC_URLS),
    chainId: reqInt("EULER_CHAIN_ID", Number(env.EULER_CHAIN_ID || 1), { min: 1 }),
    chain: String(env.EULER_CHAIN_NAME || "ethereum").toLowerCase(),
    evc: env.EULER_EVC ? reqAddress("EULER_EVC", env.EULER_EVC) : null,
    vaults: splitList(env.EULER_VAULTS).map((a) => reqAddress("EULER_VAULTS", a)),
    owners: splitList(env.EULER_OWNERS).map((a) => reqAddress("EULER_OWNERS", a)),
    ownersFile: env.EULER_OWNERS_FILE || null,
    liquidatorOwner: env.EULER_LIQUIDATOR_OWNER ? reqAddress("EULER_LIQUIDATOR_OWNER", env.EULER_LIQUIDATOR_OWNER) : null,
    liquidatorSubAccountId: reqInt("EULER_LIQUIDATOR_SUB_ID", Number(env.EULER_LIQUIDATOR_SUB_ID || 255), { min: 0, max: 255 }),
    unitOfAccountDecimals: reqInt("EULER_UOA_DECIMALS", Number(env.EULER_UOA_DECIMALS || 18), { min: 0, max: 36 }),
    unitOfAccountUsdWad: reqPos("EULER_UOA_USD", parseDecimalToScaled("EULER_UOA_USD", env.EULER_UOA_USD || "1", 18)),
    maxOwners: reqInt("EULER_MAX_OWNERS", Number(env.EULER_MAX_OWNERS || 8), { min: 1, max: 64 }),
    dexSwapFeeBps: reqBps("EULER_DEX_SWAP_FEE_BPS", BigInt(env.EULER_DEX_SWAP_FEE_BPS || "5")),
    dexSlippageBps: reqBps("EULER_DEX_SLIPPAGE_BPS", BigInt(env.EULER_DEX_SLIPPAGE_BPS || "10")),
    unwindGasUsdMicro: parseDecimalToScaled("EULER_UNWIND_GAS_USD", env.EULER_UNWIND_GAS_USD || "3", 6),
    batchBaseGasUsdMicro: parseDecimalToScaled("EULER_BATCH_BASE_GAS_USD", env.EULER_BATCH_BASE_GAS_USD || "6", 6),
    flashFeeBps: reqBps("EULER_FLASH_FEE_BPS", BigInt(env.EULER_FLASH_FEE_BPS || "0")),
    maxHeadLagS: reqInt("EULER_MAX_HEAD_LAG_S", Number(env.EULER_MAX_HEAD_LAG_S || 90), { min: 1 }),
    optimizer: {
      minNetProfitUsdMicro: parseDecimalToScaled("EULER_MIN_NET_PROFIT_USD", env.EULER_MIN_NET_PROFIT_USD || "5", 6),
      maxTelemetryAgeMs: reqInt("EULER_MAX_TELEMETRY_AGE_MS", Number(env.EULER_MAX_TELEMETRY_AGE_MS || 15_000), { min: 1 }),
    },
  };
}

/**
 * Scan all 256 sub-accounts of every owner: controllers first, then liquidity only for accounts we can liquidate.
 * `quorum` (W69, armed): the head and every pinned read (the controller lists included: an empty list one provider
 * answers alone never clears an account) come from >= 2 distinct scan providers that must agree (openScanQuorum).
 */
export async function collectEuler({ cfg, rpc, nowMs, owners, staticCache = null, quorum = false, onPin = null }) {
  const q = quorum ? await openScanQuorum(rpc, { chainId: cfg.chainId, nowMs, maxHeadLagS: cfg.maxHeadLagS }) : null;
  if (q && typeof onPin === "function") onPin({ number: q.head.number, hash: q.head.hash }); // (the armed boundary starts its proof now)
  const head = q ? q.head : await getHead(rpc);
  const lag = BigInt(Math.floor(nowMs / 1000)) - head.timestampS;
  if (lag > BigInt(cfg.maxHeadLagS)) throw new SafetyError("STALE_HEAD", `head is ${lag}s behind the PC clock`);
  if (lag < -30n) throw new SafetyError("FUTURE_HEAD", "head timestamp is ahead of the PC clock by more than 30s");
  const blockTag = toQuantity(head.number);
  const readMany = (items, opts) => (q ? q.callMany(items, opts) : callMany(rpc, items, { blockTag }));
  const vaultSet = new Set(cfg.vaults);
  let staticCacheHits = 0;
  let staticCacheMisses = 0;

  const accounts = [];
  for (const owner of owners.slice(0, cfg.maxOwners)) for (const s of enumerateSubAccounts(owner)) accounts.push({ owner, subAccountId: s.id, account: s.address });
  const ctrl = await readMany(accounts.map((a) => ({ target: cfg.evc, fn: ABI.getControllers, args: [a.account] })), { mismatchCode: "CONTROLLER_QUORUM_MISMATCH" });
  const indebted = [];
  accounts.forEach((a, i) => {
    if (!ctrl[i].ok) return;
    const vault = ctrl[i].value[0].map((v) => v.toLowerCase()).find((v) => vaultSet.has(v));
    if (vault) indebted.push({ ...a, vault });
  });

  const vaultList = [...new Set(indebted.map((a) => a.vault))];
  const s2 = [];
  for (const a of indebted) {
    s2.push({ target: a.vault, fn: ABI.accountLiquidityFull, args: [a.account, true] });
    s2.push({ target: cfg.evc, fn: ABI.lastStatusCheck, args: [a.account] });
  }
  const vp = new Map();
  const uncachedVaults = [];
  for (const v of vaultList) {
    const vKey = `euler:${cfg.chainId}:vparams:${v}`;
    // W69 r2: a quorum scan reads the vault's cool-off and discount in this same batch every time (0 added round
    // trips): an agreed governance change (600 s -> 60 s) is seen at once and replaces the cached value
    const hit = staticCache && !q ? staticCache.get(vKey, nowMs) : undefined;
    if (hit !== undefined) {
      vp.set(v, hit);
      staticCacheHits++;
    } else {
      if (staticCache) staticCacheMisses++;
      uncachedVaults.push({ v, vKey, dIdx: s2.length, cIdx: s2.length + 1 });
      s2.push({ target: v, fn: ABI.maxLiquidationDiscount, args: [] }, { target: v, fn: ABI.coolOffTime, args: [] });
    }
  }
  const r2 = await readMany(s2);
  for (const { v, vKey, dIdx, cIdx } of uncachedVaults) {
    const d = r2[dIdx];
    const c = r2[cIdx];
    if (d.ok && c.ok) {
      const val = { maxDiscountWad: (d.value[0] * WAD) / LTV_SCALE, coolOffS: c.value[0] };
      vp.set(v, val);
      if (staticCache) staticCache.set(vKey, val, nowMs);
    }
  }

  const s3 = [];
  const s3Index = new Map();
  const cachedLtvs = new Map();
  indebted.forEach((a, i) => {
    const liq = r2[2 * i];
    if (!liq.ok || !vp.has(a.vault)) return;
    for (const col of liq.value[0]) {
      const key = `${a.vault}:${col.toLowerCase()}`;
      if (cachedLtvs.has(key) || s3Index.has(key)) continue;
      const ltvCacheKey = `euler:${cfg.chainId}:ltv:${key}`;
      const hit = staticCache ? staticCache.get(ltvCacheKey, nowMs) : undefined;
      if (hit !== undefined) {
        cachedLtvs.set(key, hit);
        staticCacheHits++;
      } else {
        if (staticCache) staticCacheMisses++;
        s3Index.set(key, { idx: s3.length, ltvCacheKey });
        s3.push({ target: a.vault, fn: ABI.ltvLiquidation, args: [col] });
      }
    }
  });
  const r3 = s3.length > 0 ? await readMany(s3) : [];
  for (const [key, { idx, ltvCacheKey }] of s3Index) {
    const r = r3[idx];
    if (r && r.ok && r.value[0] > 0n) {
      cachedLtvs.set(key, r.value[0]);
      if (staticCache) staticCache.set(ltvCacheKey, r.value[0], nowMs);
    }
  }
  const toUsd = (v) => (v * cfg.unitOfAccountUsdWad) / (10n ** BigInt(cfg.unitOfAccountDecimals) * 10n ** 12n);

  const opportunities = [];
  let unreadable = 0;
  indebted.forEach((a, i) => {
    const liq = r2[2 * i];
    const chk = r2[2 * i + 1];
    const params = vp.get(a.vault);
    if (!liq.ok || !chk.ok || !params) {
      unreadable++;
      return;
    }
    const [cols, adjValues, liability] = liq.value;
    if (liability === 0n || cols.length !== adjValues.length) return;
    const collaterals = [];
    cols.forEach((col, j) => {
      const rawLtv = cachedLtvs.get(`${a.vault}:${col.toLowerCase()}`);
      if (!rawLtv || rawLtv === 0n) return;
      const ltvWad = (rawLtv * WAD) / LTV_SCALE;
      const rawUoa = (adjValues[j] * LTV_SCALE) / rawLtv; // adjusted value / LTV = market value
      collaterals.push({ vault: col.toLowerCase(), rawValueUsdMicro: toUsd(rawUoa), liquidationLtvWad: ltvWad, dexSwapFeeBps: cfg.dexSwapFeeBps, dexSlippageBps: cfg.dexSlippageBps, unwindGasUsdMicro: cfg.unwindGasUsdMicro });
    });
    opportunities.push({
      opportunityId: eulerOpportunityId(cfg.chain, a.vault, a.account),
      chain: cfg.chain,
      vault: a.vault,
      owner: a.owner,
      subAccountId: a.subAccountId,
      violator: a.account,
      liquidatorOwner: cfg.liquidatorOwner,
      liquidatorSubAccountId: cfg.liquidatorSubAccountId,
      liabilityUsdMicro: toUsd(liability) || 1n,
      collaterals,
      maxDiscountWad: params.maxDiscountWad,
      closeFactorWad: WAD,
      coolOffS: params.coolOffS,
      lastStatusCheckS: chk.value[0],
      evalClockS: head.timestampS, // chain clock on both sides of the cool-off comparison
      batchBaseGasUsdMicro: cfg.batchBaseGasUsdMicro,
      evcBatchFlashFeeBps: cfg.flashFeeBps,
      timestampMs: nowMs, // receipt clock
    });
  });
  return { opportunities, meta: { block: head.number, ...(q ? { blockHash: head.hash, freshBlock: q.freshHead.number } : {}), accountsScanned: accounts.length, indebted: indebted.length, unreadable, staticCacheHits, staticCacheMisses } };
}

/** Deterministic offline fixtures: single-collateral sub 0, multi-collateral sub 7, healthy, cool-off, dust. */
export function sampleEulerOpportunities(nowMs) {
  const usd = (n) => BigInt(n) * 1_000_000n;
  const headS = BigInt(Math.floor(nowMs / 1000));
  const owner = `0x${"12ab".repeat(10)}`;
  const col = (n, raw, ltvBps, swap = 5n, slip = 10n) => ({ vault: `0x${n.toString(16).padStart(40, "0")}`, rawValueUsdMicro: usd(raw), liquidationLtvWad: (BigInt(ltvBps) * WAD) / LTV_SCALE, dexSwapFeeBps: swap, dexSlippageBps: slip, unwindGasUsdMicro: usd(3) });
  const mk = (tag, sub, liability, collaterals, over = {}) => ({
    opportunityId: `sample:euler:${tag}`,
    chain: "monad",
    vault: `0x${"ee".repeat(20)}`,
    owner,
    subAccountId: sub,
    liquidatorOwner: `0x${"99".repeat(20)}`,
    liquidatorSubAccountId: 255,
    liabilityUsdMicro: usd(liability),
    collaterals,
    maxDiscountWad: 150n * 10n ** 15n,
    closeFactorWad: WAD,
    coolOffS: 60n,
    lastStatusCheckS: headS - 600n,
    evalClockS: headS,
    batchBaseGasUsdMicro: usd(6),
    evcBatchFlashFeeBps: 0n,
    timestampMs: nowMs,
    ...over,
  });
  return [
    mk("sub0-single", 0, 100_000, [col(0xa1, 108_000, 8_500)]),
    mk("sub7-multi", 7, 50_000, [col(0xb1, 30_000, 8_000, 5n, 5n), col(0xb2, 28_000, 7_500, 15n, 15n)]),
    mk("healthy", 3, 50_000, [col(0xc1, 90_000, 8_000)]),
    mk("cooloff", 9, 100_000, [col(0xd1, 108_000, 8_500)], { lastStatusCheckS: headS - 5n }),
    mk("dust", 12, 40, [col(0xe1, 43, 8_500)]),
  ];
}

export async function scanEuler({ cfg, rpc = null, nowMs, sample = false, readFile = readJsonFile, staticCache = null, quorum = false, onPin = null }) {
  const base = { scanner: "euler", results: [], plans: [], summary: {} };
  if (!cfg.enabled) return { ...base, status: "DISABLED" };
  try {
    let opportunities;
    let meta = {};
    if (sample) {
      opportunities = sampleEulerOpportunities(nowMs);
      meta = { sample: true };
    } else {
      let owners = [...cfg.owners];
      if (cfg.ownersFile) {
        const j = readFile("EULER_OWNERS_FILE", cfg.ownersFile);
        const list = Array.isArray(j) ? j : j?.owners;
        if (!Array.isArray(list)) throw new SafetyError("INPUT_FILE_INVALID", "owners file must be an array or {owners:[...]}");
        owners = [...owners, ...list.map((a) => reqAddress("owners file entry", a))];
      }
      owners = [...new Set(owners)];
      const missing = [];
      if (!cfg.rpcUrls.length) missing.push("rpcUrls");
      if (!cfg.evc) missing.push("evc");
      if (!cfg.vaults.length) missing.push("vaults");
      if (!owners.length) missing.push("owners");
      if (missing.length || !rpc) return { ...base, status: "UNCONFIGURED", summary: { missing } };
      ({ opportunities, meta } = await collectEuler({ cfg, rpc, nowMs, owners, staticCache, quorum, onPin }));
    }
    const results = opportunities.map((o) => {
      try {
        return evaluateEulerBatchLiquidation(o, cfg.optimizer, nowMs);
      } catch (e) {
        // one malformed account never hides the others: it is reported as a fail-closed SKIP
        return { vertical: VERTICAL, opportunityId: String(o?.opportunityId ?? "unknown"), action: ACTION_SKIP, executable: false, skipReason: `INVALID_ACCOUNT:${e?.code || "ERROR"}` };
      }
    });
    const plans = results.filter((r) => r.executable).map((r) => simulateEulerBatch(r, cfg.optimizer));
    return { ...base, status: "OK", results, plans, summary: { ...meta, evaluated: results.length, executable: plans.length } };
  } catch (e) {
    return { ...base, status: "ERROR", error: e?.code || "SCAN_FAILED", summary: { detail: String(e?.message ?? e).slice(0, 200) } };
  }
}

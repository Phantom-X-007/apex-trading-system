/**
 * APEX W69 (Lane B) — Compound v3 absorb + buyCollateral execution plan (PR 2, on compound_v3_borrower_scan.mjs). Ships
 * DISARMED: nothing here reads a key, signs or sends (LIVE_BROADCAST_CAPABLE = false). A SIMULATED_READY plan reaches the
 * existing evm_live_signer only through keeper_runner's armed path (KEEPER_LIVE_ARMED=1 + KEEPER_CASCADE_LIVE_PLANS=1),
 * and only through the durable handoff journal, in its own live.execute call (R6).
 *
 * Comet (compound-finance/comet @ f766f515, contracts/CometWithExtendedAssetList.sol "CWEAL"):
 *   absorb(absorber, accounts) (:1031-1049) seizes every collateral of each liquidatable account into the protocol
 *     (absorbInternal :1056-1112): deltaValue = sum mulFactor(mulPrice(seize, price, scale), liquidationFactor),
 *     deltaBalance = divPrice(deltaValue, basePrice, baseScale); the debt is cleared and any excess credited, so reserves
 *     (:362-368, balance - supply + borrow) fall by max(debt, deltaBalance). The absorber gets no asset (points only).
 *   buyCollateral(asset, minAmount, baseAmount, recipient) (:1122-1141) reverts NotForSale while getReserves() >= 0 and
 *     >= targetReserves (:1126), pulls baseAmount (doTransferIn), pays quoteCollateral(asset, baseAmount) (:1149-1161):
 *     discount = storeFrontPriceFactor * (1e18 - liquidationFactor) / 1e18; assetPriceDiscounted = price * (1e18 -
 *     discount) / 1e18; out = basePrice * baseAmount * assetScale / assetPriceDiscounted / baseScale (the planner's
 *     cometQuoteCollateral, exact), TooMuchSlippage below minAmount, InsufficientReserves above getCollateralReserves.
 * Executor (sealed, read-only): contracts/ApexAtomicFlashExecutorV3.sol executeFlashSteps (:207-235) with FLASH_MORPHO
 * (:54, :215-217): Morpho Blue flashLoan of the base token at 0 fee -> onMorphoFlashLoan (:246-252) runs
 *   step 0  Comet.absorb(executor, accounts)               (no token in / out; only when accounts are liquidatable)
 *   step 1  Comet.buyCollateral(asset, out, baseAmount, executor): MODE_CALL approves exactly baseAmount of the base
 *           token (reset to 0 after), tokenOut = asset, so the bought collateral is the live amount (_runSteps :312-343)
 *   step 2  SwapRouter02.exactInputSingle(asset -> base), live amountIn patched at byte 132, recipient = executor
 * then Morpho pulls the loan back; _checkNoLoss + _settle (:346-356) revert unless the base-token gain is >= minProfit.
 * absorb (0xc3cecfd2) and buyCollateral (0xe4e6e779) are not on _isForbiddenSelector (:358-370); the encoder re-checks.
 *
 * Per chain, on the scan's own quorum (same pin, >= 2 distinct providers), for each Comet with candidates:
 *   STOREFRONT ONE round: SwapRouter02 / QuoterV2 factory() (verified Uniswap V3 wiring), executor operator(); per Comet
 *            storeFrontPriceFactor, targetReserves, getReserves, baseScale, getPrice(base feed), Morpho Blue's base-token
 *            balance (flash capacity); per asset getPrice, getCollateralReserves and quoteCollateral(asset, PROBE),
 *            which must equal the exact model (MODEL_MISMATCH). reservesAfter = reserves - absorbed; >= targetReserves
 *            -> NOT_FOR_SALE (no buy is ever planned).
 *   QUOTE    ONE round, one batch per leg: QuoterV2 of every asset's bought collateral (all of it, 1/2, 1/4; capped by
 *            what the Comet holds plus the absorbed amount and by the flash capacity; a leg worth less than the owner's
 *            minimum net profit is never quoted) into the base token at fee tiers 100/500/3000/10000, and (R5) the
 *            Comet's own quoteCollateral(asset, baseAmount) at the pin, which must equal the model; the best leg must
 *            return >= baseAmount + 1 atom, else QUOTE_SHORTFALL. Without a native price: NO_NATIVE_PRICE, unquoted.
 *   SIMULATE ONE round (aave_v3_liquidation_exec.simulateOnQuorum, its R1 / R2 / R5 rules): eth_call(minProfit = MAX)
 *            from operator() at the pin's hash must revert InsufficientProfit(actual, MAX) identically on >= 2 distinct
 *            providers; eth_estimateGas on >= 2; and the R5 pull probe.
 *   PRICE    aave_v3_liquidation_exec.planEconomics (R3): net = actual (wei at the Comet's own WETH / base prices,
 *            rounded down) - ceil(gas x 1.2) x pinned base fee; the cascade bid rule.
 *
 * EXEC_PLAN_RULES (the #833 plan-builder rules, aave_v3_liquidation_exec.mjs, applied here — restack + pre-review
 * hardening of #848; every function below cites them by number):
 *   R1 PIN      Every read is the scan quorum's: hash-pinned Multicall3 batches (callMany) for wiring, storefront and
 *               quotes; the simulation, the estimate and the pull probe are raw reads at the pin's hash whose replies
 *               count only when quorum.confirmPin(p) succeeds after they landed (simulateOnQuorum); the base fee is the
 *               pinned header's. Nothing from another block or an earlier cycle is reused.
 *   R2 ANSWERS  No classification of its own: simulateOnQuorum maps the shared classifyProviderOutcome (#842); every
 *               batch is the shared callMany (strict: its only mode since #847 r3): one provider's JSON-RPC error answer refuses it
 *               (WIRING_STATE_MISMATCH / QUOTE_STATE_MISMATCH). A leg batch that fails for any reason refuses that
 *               Comet with its code: never a silent drop. >= 2 distinct providers (providerIdentity).
 *   R3 ROUNDING Exact BigInt. Costs round UP: gas units = ceil(estimate x 1.2) (planEconomics; the pre-hardening floor
 *               is fixed), baseUnitsPerEth = ceil(WETH price x baseScale / base price) so proceeds in wei round DOWN.
 *               minNetProfitWei must be > 0 (createCompoundV3ExecPlanner throws INVALID_INPUT otherwise).
 *   R4 STATUS   ONE builder, compoundExecStatusRecord (the execStatusRecord pattern): a closed-list status
 *               (COMPOUND_EXEC_STATUS_CODES, else EXEC_ERROR), whitelisted bigint / count fields, validated addresses,
 *               the calldata keccak + byte length (never the bytes), closed-form `detail`; no free-text field exists.
 *   R5 AMOUNTS  The flash loan, the buyCollateral approval and baseAmount are one number, what Comet pulls (doTransferIn
 *               of baseAmount); minAmount is quoteCollateral(asset, baseAmount) read at the pin (equal to the exact model,
 *               else MODEL_MISMATCH). The pull is MEASURED in the simulation round on every provider: the same call with
 *               buyCollateral approving baseAmount - 1 must fail at that step (StepFailed(buyStep)), else SIM_PULL_MISMATCH.
 *   R6 ONCE     The plan id (compoundV3PlanId: chain, Comet, base token, asset, pinned block hash, calldata keccak —
 *               the absorbed accounts are in the calldata) goes through the durable handoff journal
 *               (aave_v3_handoff_journal.mjs, the same file and rule as Aave): lookup first, record (fsync) then hand
 *               over, at most once across cycles and restarts; keeper_runner hands Compound plans over in their OWN
 *               live.execute call after the existing one, never inside it.
 * Refusal codes: COMPOUND_EXEC_STATUS_CODES.
 */
import { SafetyError, defineFn } from "../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { FLASH_KIND, MODE_CALL, STEP_BUILDERS, bindV3Call, encodeFunctionCall } from "./executor_v3_encoder.mjs";
import {
  EXEC_STATUS_CODES, FN as UFN, UNIV3_FEE_TIERS, UNIV3_VENUES, calldataDigest, planEconomics, simulateOnQuorum as simulate,
} from "./aave_v3_liquidation_exec.mjs";
import { COMPOUND_PLAN_SOURCE, compoundV3PlanId } from "./aave_v3_handoff_journal.mjs";
import { COMET_FACTOR_SCALE, WAD, cometQuoteCollateral, debtUnitsToWei } from "./flashloan_cascade_planner.mjs";

export const LIVE_BROADCAST_CAPABLE = false;
export const COMPOUND_V3_ABSORB_BUY_SOURCE = COMPOUND_PLAN_SOURCE;
export const ABSORB_SIG = "absorb(address,address[])";
export const BUY_COLLATERAL_SIG = "buyCollateral(address,uint256,uint256,address)";
export const MAX_ABSORB_ACCOUNTS = 8;
export const QUOTE_PROBE_BASE = 10n ** 30n; // large enough that floor rounding cannot hide a different formula
/**
 * Morpho Blue (0-fee flash lender), as evm_hidden_edges_bot/targets/morpho_targets.provenance.json; re-checked on two
 * public providers per chain 2026-12-09 (code present; it holds the base tokens of these Comets). Wrapped native =
 * the base token of each chain's verified WETH Comet (compound_v3_borrower_scan.mjs).
 */
export const MORPHO_BLUE = Object.freeze({
  1: "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb",
  8453: "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb",
  42161: "0x6c247b1f6182318877311737bac0844baa518f5e",
});
export const WRAPPED_NATIVE = Object.freeze({
  1: "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
  8453: "0x4200000000000000000000000000000000000006",
  42161: "0x82af49447d8a07e3bd95bd0d56f35241523fbab1",
});
export const FN = Object.freeze({
  storeFrontPriceFactor: defineFn("storeFrontPriceFactor()", [], ["uint256"]),
  targetReserves: defineFn("targetReserves()", [], ["uint256"]),
  getReserves: defineFn("getReserves()", [], ["int256"]),
  baseScale: defineFn("baseScale()", [], ["uint256"]),
  getPrice: defineFn("getPrice(address)", ["address"], ["uint256"]),
  getCollateralReserves: defineFn("getCollateralReserves(address)", ["address"], ["uint256"]),
  quoteCollateral: defineFn("quoteCollateral(address,uint256)", ["address", "uint256"], ["uint256"]),
  balanceOf: defineFn("balanceOf(address)", ["address"], ["uint256"]),
});

/** R4: the closed list of statuses a Compound candidate.execution record may carry (anything else: EXEC_ERROR). */
export const COMPOUND_EXEC_STATUS_CODES = Object.freeze(new Set([
  ...EXEC_STATUS_CODES,
  "IN_COMET_PLAN", "NOT_IN_PLAN", "STOREFRONT_UNREADABLE", "MODEL_MISMATCH", "NOT_FOR_SALE", "NO_COLLATERAL_FOR_SALE",
  "NO_FLASH_CAPACITY", "NO_NATIVE_PRICE",
]));
const ADDRESS_RE = /^0x[0-9a-f]{40}$/;
const DIGEST_RE = /^0x[0-9a-f]{64}$/;
const PLAN_ID_RE = /^compound_v3_absorb_buy:[1-9][0-9]{0,15}:0x[0-9a-f]{64}$/;
const isCount = (v) => Number.isSafeInteger(v) && v >= 0;
const isAddr = (v) => typeof v === "string" && ADDRESS_RE.test(v);
const EXEC_BIGINTS = ["simulatedProfit", "profitWei", "gasEstimate", "gasUnits", "gasCostWei", "netProfitWei", "priorityBidWei", "maxPriorityFeePerGasWei", "netAfterBidWei"];
const QUOTE_BIGINTS = ["baseAmount", "collateralOut", "amountOut", "feeTier", "required"];
const STOREFRONT_BIGINTS = ["reserves", "reservesAfter", "targetReserves", "flashCapacity"];
const DETAIL_SHAPES = Object.freeze({
  rpcErrorCode: Number.isSafeInteger,
  revertSelector: (v) => typeof v === "string" && /^0x[0-9a-f]{8}$/.test(v),
  answers: isCount, distinctProviders: isCount, distinctAnswers: isCount, nonQuantity: isCount, malformed: isCount,
  gasLow: (v) => typeof v === "bigint", gasHigh: (v) => typeof v === "bigint",
});

/**
 * R4 STATUS — THE builder of every record the Compound planner returns. Copies only a closed-list status, validated
 * addresses (executor, the quote's asset, the absorbed accounts, planOf), whitelisted bigint / count fields, the calldata
 * digest and closed-form `detail`. A SIMULATED_READY record keeps its non-enumerable signer form (livePlan).
 */
export function compoundExecStatusRecord(r) {
  const out = { status: typeof r?.status === "string" && COMPOUND_EXEC_STATUS_CODES.has(r.status) ? r.status : "EXEC_ERROR" };
  if (isAddr(r?.executor)) out.executor = r.executor;
  if (isAddr(r?.planOf)) out.planOf = r.planOf;
  if (r?.flashLender === "MORPHO") out.flashLender = "MORPHO";
  if (r?.quote && typeof r.quote === "object") {
    const q = isAddr(r.quote.asset) ? { asset: r.quote.asset } : {};
    for (const k of QUOTE_BIGINTS) if (typeof r.quote[k] === "bigint") q[k] = r.quote[k];
    out.quote = q;
  }
  if (r?.storefront && typeof r.storefront === "object") {
    const s = {};
    for (const k of STOREFRONT_BIGINTS) if (typeof r.storefront[k] === "bigint") s[k] = r.storefront[k];
    if (Array.isArray(r.storefront.absorbed) && r.storefront.absorbed.every(isAddr)) s.absorbed = [...r.storefront.absorbed];
    out.storefront = s;
  }
  if (typeof r?.calldataKeccak === "string" && DIGEST_RE.test(r.calldataKeccak)) out.calldataKeccak = r.calldataKeccak;
  if (isCount(r?.calldataBytes)) out.calldataBytes = r.calldataBytes;
  for (const k of EXEC_BIGINTS) if (typeof r?.[k] === "bigint") out[k] = r[k];
  if (isCount(r?.gasEstimates)) out.gasEstimates = r.gasEstimates;
  if (r?.detail && typeof r.detail === "object") {
    const d = {};
    for (const [k, ok] of Object.entries(DETAIL_SHAPES)) if (Object.hasOwn(r.detail, k) && ok(r.detail[k])) d[k] = r.detail[k];
    if (Object.keys(d).length) out.detail = d;
  }
  if (out.status === "SIMULATED_READY" && r?.livePlan && typeof r.livePlan === "object") {
    if (typeof r.livePlan.id === "string" && PLAN_ID_RE.test(r.livePlan.id)) out.planId = r.livePlan.id;
    Object.defineProperty(out, "livePlan", { enumerable: false, value: r.livePlan });
  }
  return out;
}

const refuse = (code, msg, extra = {}) => Object.assign(new SafetyError(code, msg), extra);
/** R4: a thrown refusal as a record (its closed code + structured detail; the message is never copied). */
const asRefusal = (e) => ({
  status: typeof e?.code === "string" ? e.code : "EXEC_ERROR",
  detail: { ...(Number.isSafeInteger(e?.code) ? { rpcErrorCode: e.code } : {}), ...(e?.detail ?? {}) },
  ...(e?.quote ? { quote: e.quote } : {}), ...(e?.storefront ? { storefront: e.storefront } : {}), ...(e?.digest ?? {}),
});
const ceilDiv = (a, b) => (a + b - 1n) / b; // a >= 0n, b > 0n
function assertMinNet(settings) {
  if (typeof settings?.minNetProfitWei !== "bigint" || settings.minNetProfitWei <= 0n) throw refuse("INVALID_INPUT", "settings.minNetProfitWei must be a bigint > 0");
}

/** Reserves after absorbing `accounts` ([{ debt, collateral: [{ asset, balance }] }]): reserves - sum max(debt, deltaBalance). */
export function reservesAfterAbsorb({ reserves, basePrice, baseScale, assets }, accounts) {
  let out = reserves;
  for (const a of accounts) {
    let deltaValue = 0n;
    for (const { asset, balance } of a.collateral) {
      const x = assets.get(asset);
      deltaValue += (((balance * x.price) / x.scale) * x.liquidationFactor) / COMET_FACTOR_SCALE; // mulFactor(mulPrice(...))
    }
    const deltaBalance = (deltaValue * baseScale) / basePrice; // divPrice
    out -= a.debt > deltaBalance ? a.debt : deltaBalance;
  }
  return out;
}

/** The largest baseAmount <= cap whose exact quote stays within `available` collateral (0 when none). */
export function maxBuyBase(comet, asset, available, cap) {
  if (available === 0n || cap === 0n) return 0n;
  if (cometQuoteCollateral(comet, asset, cap) <= available) return cap;
  let [lo, hi] = [0n, cap];
  while (hi - lo > 1n) {
    const mid = (lo + hi) / 2n;
    if (cometQuoteCollateral(comet, asset, mid) <= available) lo = mid;
    else hi = mid;
  }
  return lo;
}

/**
 * Step[] + bound executeFlashSteps call: Morpho flash of the base token -> [absorb] -> buyCollateral -> swap -> repay.
 * R5: flash amount = buyCollateral's baseAmount = its approval (Comet pulls exactly baseAmount); `approveAmount` differs
 * only in the pull probe (baseAmount - 1; 0 would mean "the live amount" to the executor).
 */
export function buildCompoundV3AbsorbBuyCall({ executor, morpho, comet, router, baseToken, asset, accounts, baseAmount, minAmount, feeTier, baseUnitsPerEth, minNetProfitWei, approveAmount = baseAmount }) {
  if (typeof baseAmount !== "bigint" || baseAmount <= 0n) throw refuse("FLASH_AMOUNT_INVALID", "baseAmount must be > 0");
  if (typeof approveAmount !== "bigint" || approveAmount <= 0n || approveAmount > baseAmount) throw refuse("FLASH_AMOUNT_INVALID", "approveAmount must be in (0, baseAmount]");
  const steps = [];
  if (accounts.length) steps.push(STEP_BUILDERS.raw({ target: comet, callData: encodeFunctionCall(ABSORB_SIG, [executor, accounts]) }));
  steps.push(STEP_BUILDERS.raw({
    target: comet, tokenIn: baseToken, tokenOut: asset, mode: MODE_CALL, amountIn: approveAmount,
    callData: encodeFunctionCall(BUY_COLLATERAL_SIG, [asset, minAmount, baseAmount, executor]),
  }));
  steps.push(STEP_BUILDERS.uniV3ExactInputSingle({ router, tokenIn: asset, tokenOut: baseToken, fee: feeTier, recipient: executor }));
  // the signer spends only profitToWei(minProfit) - gas: the owner's minimum net (all but its own 1 wei) is reserved here
  const profitToWei = (raw) => (typeof raw !== "bigint" || raw < 0n ? null : ((w) => (w > 0n ? w : 0n))(debtUnitsToWei(raw, baseUnitsPerEth) - (minNetProfitWei - 1n)));
  return bindV3Call("FLASH_STEPS", { flashKind: FLASH_KIND.MORPHO, provider: morpho, loanToken: baseToken, amount: baseAmount, steps, profitToken: baseToken, minProfit: 1n, profitToWei });
}

/**
 * STOREFRONT rows for one Comet group -> its exact state. A Comet-level view that reverts is STOREFRONT_UNREADABLE. An
 * asset whose price, collateral reserves or quote reverts is never bought (`buyable: false`; live: a depegged asset
 * whose discounted price floors to 0 makes quoteCollateral divide by zero), but it may still be absorbed, so its price
 * must read when it is (planGroup). A quote that differs from the exact model is MODEL_MISMATCH for the whole Comet.
 */
function readStorefront(g, rows) {
  if (rows.slice(0, 6).some((r) => !r.ok)) throw refuse("STOREFRONT_UNREADABLE", "a storefront view reverted");
  const [sfpf, target, reserves, baseScale, basePrice, capacity] = rows.slice(0, 6).map((r) => r.value[0]);
  if (basePrice === 0n || baseScale === 0n) throw refuse("STOREFRONT_UNREADABLE", "zero base price or scale");
  const comet = { storeFrontPriceFactor: sfpf, basePrice, baseScale };
  const assets = new Map(g.assets.map((x, i) => {
    const [p, cr, q] = rows.slice(6 + 3 * i, 9 + 3 * i);
    const a = { asset: x.asset, scale: x.scale, liquidationFactor: x.liquidationFactor, price: p.ok && p.value[0] > 0n ? p.value[0] : null, collateralReserves: cr.ok ? cr.value[0] : 0n };
    a.buyable = a.price !== null && cr.ok && q.ok;
    if (a.buyable && cometQuoteCollateral(comet, a, QUOTE_PROBE_BASE) !== q.value[0]) throw refuse("MODEL_MISMATCH", "quoteCollateral differs from the exact model");
    return [x.asset, a];
  }));
  return { comet, target, reserves, capacity, assets };
}

/** One Comet: STOREFRONT state -> its legs to quote (or a refusal). */
function planGroup(g, sf, chainId, minNetProfitWei) {
  const accounts = g.candidates.filter((c) => c.collateralReadable).slice(0, MAX_ABSORB_ACCOUNTS);
  const absorbed = new Map();
  for (const c of accounts) for (const { asset, balance } of c.collateral) absorbed.set(asset, (absorbed.get(asset) ?? 0n) + balance);
  for (const asset of absorbed.keys()) if (sf.assets.get(asset)?.price == null) throw refuse("STOREFRONT_UNREADABLE", "no price for an absorbed collateral");
  const reservesAfter = reservesAfterAbsorb({ reserves: sf.reserves, basePrice: sf.comet.basePrice, baseScale: sf.comet.baseScale, assets: sf.assets }, accounts.map((c) => ({ debt: c.borrowBalance, collateral: c.collateral })));
  const storefront = { reserves: sf.reserves, reservesAfter, targetReserves: sf.target, flashCapacity: sf.capacity, absorbed: accounts.map((c) => c.borrower) };
  if (reservesAfter >= 0n && reservesAfter >= sf.target) throw refuse("NOT_FOR_SALE", "reserves after the absorb are at or above targetReserves", { storefront });
  if (sf.capacity === 0n) throw refuse("NO_FLASH_CAPACITY", "Morpho Blue holds none of the base token", { storefront });
  const native = WRAPPED_NATIVE[chainId];
  const wn = sf.assets.get(native);
  // R3: base units per ETH rounded UP, so a profit converted to wei rounds DOWN
  const baseUnitsPerEth = g.baseToken === native ? sf.comet.baseScale : wn?.price ? ceilDiv(wn.price * sf.comet.baseScale, sf.comet.basePrice) : 0n;
  if (baseUnitsPerEth === 0n) throw refuse("NO_NATIVE_PRICE", "the Comet prices neither the wrapped native token nor a wrapped-native base", { storefront });
  // a buy worth less than the owner's minimum net profit cannot clear it (live: every Comet holds dust inventories)
  const minBase = (minNetProfitWei * baseUnitsPerEth) / WAD;
  const legs = [];
  for (const a of sf.assets.values()) {
    if (!a.buyable) continue;
    const b = maxBuyBase(sf.comet, a, a.collateralReserves + (absorbed.get(a.asset) ?? 0n), sf.capacity);
    for (const base of [...new Set([b, b / 2n, b / 4n])].filter((x) => x > 0n && x >= minBase)) legs.push({ asset: a.asset, baseAmount: base, collateralOut: cometQuoteCollateral(sf.comet, a, base) });
  }
  if (!legs.length) throw refuse("NO_COLLATERAL_FOR_SALE", "the Comet holds no collateral worth the minimum net profit", { storefront });
  return { accounts, storefront, legs, baseUnitsPerEth };
}

/** R2 / R5: one leg's quote batch: QuoterV2 at every fee tier, then Comet's own quoteCollateral(asset, baseAmount). */
const legItems = (venue, g, leg) => [
  ...UNIV3_FEE_TIERS.map((f) => ({ target: venue.quoter, fn: UFN.quote, args: [leg.asset, g.baseToken, leg.collateralOut, f, 0n] })),
  { target: g.comet, fn: FN.quoteCollateral, args: [leg.asset, leg.baseAmount] },
];

/** QUOTE rows (one batch per leg) -> the best leg (largest swapOut - baseAmount; the flash loan is free). */
function bestLeg(p, rowsPerLeg) {
  let best = null;
  p.legs.forEach((leg, i) => {
    const rows = rowsPerLeg[i];
    // R5: minAmount is Comet's own quote at the pin for exactly this baseAmount, and it must be the exact model's
    const cq = rows[UNIV3_FEE_TIERS.length];
    if (!cq.ok || cq.value[0] !== leg.collateralOut) throw refuse("MODEL_MISMATCH", "quoteCollateral(asset, baseAmount) at the pin is not the exact model", { storefront: p.storefront });
    UNIV3_FEE_TIERS.forEach((feeTier, t) => {
      const r = rows[t];
      if (!r.ok) return; // (no pool at this tier: a reverted row, agreed by every provider)
      const net = r.value[0] - leg.baseAmount;
      if (!best || net > best.net) best = { ...leg, feeTier, amountOut: r.value[0], net };
    });
  });
  if (!best) throw refuse("NO_SWAP_ROUTE", "no Uniswap V3 pool quotes any collateral into the base token", { storefront: p.storefront });
  const quote = { asset: best.asset, baseAmount: best.baseAmount, collateralOut: best.collateralOut, amountOut: best.amountOut, feeTier: best.feeTier, required: best.baseAmount + 1n };
  if (best.amountOut < quote.required) throw refuse("QUOTE_SHORTFALL", "the best quote is below the flash repayment + minProfit", { quote, storefront: p.storefront });
  return quote;
}

/** SIMULATE + PRICE one planned Comet; returns the record (livePlan non-enumerable) or throws its refusal. */
async function execute({ quorum, chainId, g, p, quote, venue, executor, operator, settings }) {
  const extra = { quote, storefront: p.storefront };
  if (!executor) throw refuse("EXECUTOR_NOT_CONFIGURED", "no executor configured for this chain", extra);
  if (!operator) throw refuse("EXECUTOR_OPERATOR_UNSET", "executor.operator() is zero or unreadable", extra);
  const accounts = p.accounts.map((c) => c.borrower);
  const args = {
    executor, morpho: MORPHO_BLUE[chainId], comet: g.comet, router: venue.router, baseToken: g.baseToken, asset: quote.asset, accounts,
    baseAmount: quote.baseAmount, minAmount: quote.collateralOut, feeTier: quote.feeTier, baseUnitsPerEth: p.baseUnitsPerEth, minNetProfitWei: settings.minNetProfitWei,
  };
  const binding = buildCompoundV3AbsorbBuyCall(args);
  const digest = calldataDigest(binding.data); // R4: the status file's only trace of the calldata
  // R5: the same call with buyCollateral approving baseAmount - 1 must fail at the buy step on every provider
  if (quote.baseAmount < 2n) throw refuse("SIM_PULL_UNPROVABLE", "a 1-atom buy cannot be under-approved", { ...extra, digest });
  const pullProbe = buildCompoundV3AbsorbBuyCall({ ...args, approveAmount: quote.baseAmount - 1n });
  const pullStep = accounts.length ? 1n : 0n;
  let sim;
  try {
    sim = await simulate(quorum, { executor, operator, binding, pullProbe, pullStep });
  } catch (e) {
    throw Object.assign(e, extra, { digest });
  }
  const baseFeeWei = quorum.head.baseFeePerGas; // R1: the pinned header's base fee
  const profitWei = debtUnitsToWei(sim.actual, p.baseUnitsPerEth); // R3: rounded DOWN
  const econ = planEconomics({ profitWei, gasEstimate: sim.gasEstimate, baseFeeWei, settings }); // R3: gas units ceil, min net > 0
  const record = { executor, ...extra, ...digest, flashLender: "MORPHO", simulatedProfit: sim.actual, profitWei, gasEstimate: sim.gasEstimate, gasEstimates: sim.gasEstimates, ...econ };
  if (econ.status !== "SIMULATED_READY") return record;
  // R6: the id binds chain, Comet, base token, asset, the pinned block hash and the calldata keccak
  const id = compoundV3PlanId({ chainId, comet: g.comet, baseToken: g.baseToken, asset: quote.asset, pinHash: quorum.head.hash, calldataKeccak: digest.calldataKeccak });
  if (id === null) throw refuse("INVALID_INPUT", "the plan id cannot be bound (chain / addresses / pin hash)", { ...extra, digest });
  // the signer plan: never in keeper_status.json (non-enumerable), reachable only by the armed runner through the journal
  return Object.defineProperty(record, "livePlan", {
    enumerable: false,
    value: Object.freeze({
      id, source: COMPOUND_V3_ABSORB_BUY_SOURCE, chainId, kind: "V3", comet: g.comet, baseToken: g.baseToken, asset: quote.asset, absorbed: accounts,
      calldataKeccak: digest.calldataKeccak, to: executor, data: binding.data, value: 0n, v3: binding,
      expectedProfitWei: econ.netProfitWei, priorityFeeHintWei: econ.maxPriorityFeePerGasWei,
      pricedAtBlock: quorum.head.number, pricedAtBlockHash: quorum.head.hash, pricedAtBaseFeeWei: baseFeeWei,
    }),
  });
}

/**
 * Per-chain execution planner the Comet scan calls on the same quorum: ({ quorum, chainId, candidates }) -> { results
 * (one per candidate: the Comet's plan on its first candidate, IN_COMET_PLAN / NOT_IN_PLAN on the others; every record
 * through compoundExecStatusRecord, R4), timing }. Never throws once created. settings: keeperCascadeSettings
 * (bidShareBps, minNetProfitWei > 0 (R3: else INVALID_INPUT at creation), maxTxCostCapWei).
 */
export function createCompoundV3ExecPlanner({ executors = new Map(), settings, clock = () => performance.now() }) {
  assertMinNet(settings); // R3: a minimum net of 0 would forward a break-even plan
  return async ({ quorum, chainId, candidates }) => {
    const t0 = clock();
    const timing = { storefrontMs: 0, quoteMs: 0, simMs: 0, execRounds: 0 };
    const groups = [];
    for (const c of candidates) {
      let g = groups.find((x) => x.comet === c.comet);
      if (!g) groups.push((g = { comet: c.comet, market: c.market, baseToken: c.baseToken, baseFeed: c.baseFeed, assets: c.assets, candidates: [] }));
      g.candidates.push(c);
    }
    const perGroup = new Map();
    const venue = UNIV3_VENUES[chainId];
    const executor = executors.get(chainId) ?? null;
    try {
      if (!venue || !MORPHO_BLUE[chainId]) throw refuse("CHAIN_UNSUPPORTED", "no verified venue for this chain");
      const shared = [{ target: venue.router, fn: UFN.factory }, { target: venue.quoter, fn: UFN.factory }, ...(executor ? [{ target: executor, fn: UFN.operator }] : [])];
      const sfItems = (g) => [
        ...["storeFrontPriceFactor", "targetReserves", "getReserves", "baseScale"].map((k) => ({ target: g.comet, fn: FN[k] })),
        { target: g.comet, fn: FN.getPrice, args: [g.baseFeed] }, { target: g.baseToken, fn: FN.balanceOf, args: [MORPHO_BLUE[chainId]] },
        ...g.assets.flatMap((x) => [
          { target: g.comet, fn: FN.getPrice, args: [x.priceFeed] }, { target: g.comet, fn: FN.getCollateralReserves, args: [x.asset] },
          { target: g.comet, fn: FN.quoteCollateral, args: [x.asset, QUOTE_PROBE_BASE] },
        ]),
      ];
      // R2: every batch strict (the shared reader's only mode, #847 r3) — one provider's JSON-RPC error answer refuses it
      const quoteOpts = { mismatchCode: "QUOTE_STATE_MISMATCH" };
      const wiringOpts = { mismatchCode: "WIRING_STATE_MISMATCH" };
      // STOREFRONT: one parallel round (shared wiring + every Comet's state)
      const [s, ...sf] = await Promise.allSettled([quorum.callMany(shared, wiringOpts), ...groups.map((g) => quorum.callMany(sfItems(g), quoteOpts))]);
      Object.assign(timing, { storefrontMs: clock() - t0, execRounds: 1 });
      if (s.status === "rejected") throw s.reason;
      if (s.value.slice(0, 2).some((r) => !r.ok || r.value[0] !== venue.factory)) throw refuse("VENUE_WIRING_CHANGED", "SwapRouter02 / QuoterV2 factory() is not the verified Uniswap V3 factory");
      const operator = executor && s.value[2].ok && s.value[2].value[0] !== "0x0000000000000000000000000000000000000000" ? s.value[2].value[0] : null;
      const plans = groups.map((g, i) => {
        try {
          if (sf[i].status === "rejected") throw sf[i].reason;
          return planGroup(g, readStorefront(g, sf[i].value), chainId, settings.minNetProfitWei);
        } catch (e) {
          perGroup.set(g.comet, asRefusal(e));
          return null;
        }
      });
      // QUOTE: one parallel round; one batch per leg (its fee tiers + Comet's quote): a large quote crosses many ticks,
      // and 30M gas does not hold ~100 of them (live). R2: any leg batch that fails refuses that Comet with its code.
      const t1 = clock();
      const qs = await Promise.all(groups.map((g, i) => (plans[i] ? Promise.allSettled(plans[i].legs.map((leg) => quorum.callMany(legItems(venue, g, leg), quoteOpts))) : null)));
      if (plans.some(Boolean)) Object.assign(timing, { quoteMs: clock() - t1, execRounds: 2 });
      // SIMULATE + PRICE: one parallel round (every planned Comet on every pinned provider)
      const t2 = clock();
      let simulated = false;
      await Promise.all(groups.map(async (g, i) => {
        if (!plans[i]) return;
        try {
          const failed = qs[i].find((r) => r.status === "rejected");
          if (failed) throw Object.assign(failed.reason ?? refuse("EXEC_ERROR", "quote batch failed"), { storefront: plans[i].storefront });
          const quote = bestLeg(plans[i], qs[i].map((r) => r.value));
          simulated ||= Boolean(executor && operator);
          perGroup.set(g.comet, await execute({ quorum, chainId, g, p: plans[i], quote, venue, executor, operator, settings }));
        } catch (e) {
          perGroup.set(g.comet, asRefusal(e));
        }
      }));
      if (simulated) Object.assign(timing, { simMs: clock() - t2, execRounds: 3 });
    } catch (e) {
      for (const g of groups) if (!perGroup.has(g.comet)) perGroup.set(g.comet, asRefusal(e));
    }
    const results = candidates.map((c) => {
      const g = groups.find((x) => x.comet === c.comet);
      if (g.candidates[0] === c) return perGroup.get(c.comet);
      const inPlan = c.collateralReadable && g.candidates.filter((x) => x.collateralReadable).indexOf(c) < MAX_ABSORB_ACCOUNTS;
      return { status: inPlan ? "IN_COMET_PLAN" : "NOT_IN_PLAN", planOf: g.candidates[0].borrower };
    });
    return { results: results.map(compoundExecStatusRecord), timing }; // R4: every record through the ONE builder
  };
}

/** The armed runner's view: every SIMULATED_READY signer plan in one Compound discovery status (chains in order). */
export function compoundV3LivePlans(status) {
  return (status?.chains ?? []).flatMap((ch) => (ch.candidates ?? []).map((c) => c.execution?.livePlan).filter(Boolean));
}

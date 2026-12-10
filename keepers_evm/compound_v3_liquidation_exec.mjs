/**
 * APEX W69 (Lane B) — Compound v3 absorb + buyCollateral execution plan (PR 2, on compound_v3_borrower_scan.mjs). Ships
 * DISARMED: nothing here reads a key, signs or sends (LIVE_BROADCAST_CAPABLE = false). A SIMULATED_READY plan reaches the
 * existing evm_live_signer only through keeper_runner's armed path (KEEPER_LIVE_ARMED=1 + KEEPER_CASCADE_LIVE_PLANS=1).
 *
 * Comet (compound-finance/comet @ f766f515, contracts/CometWithExtendedAssetList.sol "CWEAL"):
 *   absorb(absorber, accounts) (:1031-1049) seizes every collateral of each liquidatable account into the protocol
 *     (absorbInternal :1056-1112): deltaValue = sum mulFactor(mulPrice(seize, price, scale), liquidationFactor),
 *     deltaBalance = divPrice(deltaValue, basePrice, baseScale); the debt is cleared and any excess credited, so reserves
 *     (:362-368, balance - supply + borrow) fall by max(debt, deltaBalance). The absorber gets no asset (points only).
 *   buyCollateral(asset, minAmount, baseAmount, recipient) (:1122-1141) reverts NotForSale while getReserves() >= 0 and
 *     >= targetReserves (:1126), pulls baseAmount, pays quoteCollateral(asset, baseAmount) (:1149-1161):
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
 *            minimum net profit is never quoted) into the base token at fee tiers 100/500/3000/10000; the best leg must
 *            return >= baseAmount + 1 atom, else QUOTE_SHORTFALL. Without a native price: NO_NATIVE_PRICE, unquoted.
 *   SIMULATE ONE round (aave_v3_liquidation_exec.simulate): eth_call(minProfit = MAX) from operator() at the pin's hash
 *            must revert InsufficientProfit(actual, MAX) identically on >= 2 providers; eth_estimateGas on >= 2.
 *   PRICE    net = actual (wei at the Comet's own WETH / base prices) - gas x 1.2 x pinned base fee; the cascade bid rule.
 * Refusal codes: CHAIN_UNSUPPORTED, VENUE_WIRING_CHANGED, STOREFRONT_UNREADABLE, MODEL_MISMATCH, NOT_FOR_SALE,
 * NO_COLLATERAL_FOR_SALE, NO_FLASH_CAPACITY, NO_SWAP_ROUTE, QUOTE_SHORTFALL, NO_NATIVE_PRICE, EXECUTOR_NOT_CONFIGURED,
 * EXECUTOR_OPERATOR_UNSET, the simulation's (SIM_*, GAS_ESTIMATE_UNAVAILABLE), GAS_EXCEEDS_PROFIT and the bid rule's.
 */
import { SafetyError, defineFn, errText } from "../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { FLASH_KIND, MODE_CALL, STEP_BUILDERS, bindV3Call, encodeFunctionCall } from "./executor_v3_encoder.mjs";
import { FN as UFN, GAS_HEADROOM_BPS, UNIV3_FEE_TIERS, UNIV3_VENUES, simulateOnQuorum as simulate } from "./aave_v3_liquidation_exec.mjs";
import { BPS, COMET_FACTOR_SCALE, WAD, cometQuoteCollateral, computeKeeperPriorityBid, debtUnitsToWei } from "./flashloan_cascade_planner.mjs";

export const LIVE_BROADCAST_CAPABLE = false;
export const COMPOUND_V3_ABSORB_BUY_SOURCE = "compound_v3_absorb_buy";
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

const refuse = (code, msg, extra = {}) => Object.assign(new SafetyError(code, msg), extra);
const asRefusal = (e) => ({ status: e?.code ?? "EXEC_ERROR", error: errText(e, 160), ...(e?.quote ? { quote: e.quote } : {}), ...(e?.storefront ? { storefront: e.storefront } : {}) });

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

/** Step[] + bound executeFlashSteps call: Morpho flash of the base token -> [absorb] -> buyCollateral -> swap -> repay. */
export function buildCompoundV3AbsorbBuyCall({ executor, morpho, comet, router, baseToken, asset, accounts, baseAmount, minAmount, feeTier, baseUnitsPerEth, minNetProfitWei }) {
  const steps = [];
  if (accounts.length) steps.push(STEP_BUILDERS.raw({ target: comet, callData: encodeFunctionCall(ABSORB_SIG, [executor, accounts]) }));
  steps.push(STEP_BUILDERS.raw({
    target: comet, tokenIn: baseToken, tokenOut: asset, mode: MODE_CALL, amountIn: baseAmount,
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
  if (rows.slice(0, 6).some((r) => !r.ok)) throw refuse("STOREFRONT_UNREADABLE", `${g.comet}: a storefront view reverted`);
  const [sfpf, target, reserves, baseScale, basePrice, capacity] = rows.slice(0, 6).map((r) => r.value[0]);
  if (basePrice === 0n || baseScale === 0n) throw refuse("STOREFRONT_UNREADABLE", "zero base price or scale");
  const comet = { storeFrontPriceFactor: sfpf, basePrice, baseScale };
  const assets = new Map(g.assets.map((x, i) => {
    const [p, cr, q] = rows.slice(6 + 3 * i, 9 + 3 * i);
    const a = { asset: x.asset, scale: x.scale, liquidationFactor: x.liquidationFactor, price: p.ok && p.value[0] > 0n ? p.value[0] : null, collateralReserves: cr.ok ? cr.value[0] : 0n };
    a.buyable = a.price !== null && cr.ok && q.ok;
    if (a.buyable && cometQuoteCollateral(comet, a, QUOTE_PROBE_BASE) !== q.value[0]) throw refuse("MODEL_MISMATCH", `quoteCollateral(${x.asset}) differs from the exact model`);
    return [x.asset, a];
  }));
  return { comet, target, reserves, capacity, assets };
}

/** One Comet: STOREFRONT state -> its best leg's quote requests (or a refusal). */
function planGroup(g, sf, chainId, minNetProfitWei) {
  const accounts = g.candidates.filter((c) => c.collateralReadable).slice(0, MAX_ABSORB_ACCOUNTS);
  const absorbed = new Map();
  for (const c of accounts) for (const { asset, balance } of c.collateral) absorbed.set(asset, (absorbed.get(asset) ?? 0n) + balance);
  for (const asset of absorbed.keys()) if (sf.assets.get(asset)?.price == null) throw refuse("STOREFRONT_UNREADABLE", `no price for absorbed collateral ${asset}`);
  const reservesAfter = reservesAfterAbsorb({ reserves: sf.reserves, basePrice: sf.comet.basePrice, baseScale: sf.comet.baseScale, assets: sf.assets }, accounts.map((c) => ({ debt: c.borrowBalance, collateral: c.collateral })));
  const storefront = { reserves: sf.reserves, reservesAfter, targetReserves: sf.target, flashCapacity: sf.capacity, absorbed: accounts.map((c) => c.borrower) };
  if (reservesAfter >= 0n && reservesAfter >= sf.target) throw refuse("NOT_FOR_SALE", `reserves after absorb ${reservesAfter} >= targetReserves ${sf.target}`, { storefront });
  if (sf.capacity === 0n) throw refuse("NO_FLASH_CAPACITY", "Morpho Blue holds none of the base token", { storefront });
  const native = WRAPPED_NATIVE[chainId];
  const wn = sf.assets.get(native);
  const baseUnitsPerEth = g.baseToken === native ? sf.comet.baseScale : wn?.price ? (wn.price * sf.comet.baseScale) / sf.comet.basePrice : 0n;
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

/** QUOTE rows (one batch of fee tiers per leg) -> the best leg (largest swapOut - baseAmount; the flash loan is free). */
function bestLeg(p, batches) {
  let best = null;
  p.legs.forEach((leg, i) => UNIV3_FEE_TIERS.forEach((feeTier, t) => {
    const r = batches[i].status === "fulfilled" ? batches[i].value[t] : null; // (a batch that failed is no quote)
    if (!r?.ok) return;
    const net = r.value[0] - leg.baseAmount;
    if (!best || net > best.net) best = { ...leg, feeTier, amountOut: r.value[0], net };
  }));
  if (!best) throw refuse("NO_SWAP_ROUTE", "no Uniswap V3 pool quotes any collateral into the base token", { storefront: p.storefront });
  const quote = { asset: best.asset, baseAmount: best.baseAmount, collateralOut: best.collateralOut, amountOut: best.amountOut, feeTier: best.feeTier, required: best.baseAmount + 1n };
  if (best.amountOut < quote.required) throw refuse("QUOTE_SHORTFALL", `quote ${best.amountOut} < flash repayment + minProfit ${quote.required}`, { quote, storefront: p.storefront });
  return quote;
}

/** SIMULATE + PRICE one planned Comet; returns the record (livePlan non-enumerable) or throws its refusal. */
async function execute({ quorum, chainId, g, p, quote, venue, executor, operator, settings }) {
  const extra = { quote, storefront: p.storefront };
  if (!executor) throw refuse("EXECUTOR_NOT_CONFIGURED", `KEEPER_EXECUTOR_V3_ADDRESS_${chainId} is not set`, extra);
  if (!operator) throw refuse("EXECUTOR_OPERATOR_UNSET", "executor.operator() is zero or unreadable", extra);
  const accounts = p.accounts.map((c) => c.borrower);
  const binding = buildCompoundV3AbsorbBuyCall({
    executor, morpho: MORPHO_BLUE[chainId], comet: g.comet, router: venue.router, baseToken: g.baseToken, asset: quote.asset, accounts,
    baseAmount: quote.baseAmount, minAmount: quote.collateralOut, feeTier: quote.feeTier, baseUnitsPerEth: p.baseUnitsPerEth, minNetProfitWei: settings.minNetProfitWei,
  });
  let sim;
  try {
    sim = await simulate(quorum, { executor, operator, binding });
  } catch (e) {
    throw Object.assign(e, extra);
  }
  const gasUnits = (sim.gasEstimate * GAS_HEADROOM_BPS) / BPS;
  const baseFeeWei = quorum.head.baseFeePerGas;
  const profitWei = debtUnitsToWei(sim.actual, p.baseUnitsPerEth);
  const gasCostWei = gasUnits * baseFeeWei;
  const netProfitWei = profitWei - gasCostWei;
  const record = { status: "SIMULATED_READY", executor, ...extra, flashLender: "MORPHO", simulatedProfit: sim.actual, profitWei, gasEstimate: sim.gasEstimate, gasUnits, gasCostWei, netProfitWei };
  if (netProfitWei <= 0n) return { ...record, status: "GAS_EXCEEDS_PROFIT" };
  const bid = computeKeeperPriorityBid({ netProfitWei, gasUnits, baseFeeWei, bidShareBps: settings.bidShareBps, minNetProfitWei: settings.minNetProfitWei, maxTxCostCapWei: settings.maxTxCostCapWei });
  const priced = { ...record, priorityBidWei: bid.priorityBidWei, maxPriorityFeePerGasWei: bid.maxPriorityFeePerGasWei, netAfterBidWei: bid.netAfterBidWei };
  if (!bid.shouldSend) return { ...priced, status: bid.reason };
  // the signer plan: never in keeper_status.json (non-enumerable), reachable only by the armed runner
  return Object.defineProperty(priced, "livePlan", {
    enumerable: false,
    value: Object.freeze({
      id: `${COMPOUND_V3_ABSORB_BUY_SOURCE}:${chainId}:${g.comet}:${quote.asset}`, source: COMPOUND_V3_ABSORB_BUY_SOURCE, chainId, kind: "V3",
      to: executor, data: binding.data, value: 0n, v3: binding, expectedProfitWei: netProfitWei, priorityFeeHintWei: bid.maxPriorityFeePerGasWei,
      pricedAtBlock: quorum.head.number, pricedAtBlockHash: quorum.head.hash, pricedAtBaseFeeWei: baseFeeWei,
    }),
  });
}

/**
 * Per-chain execution planner the Comet scan calls on the same quorum: ({ quorum, chainId, candidates }) -> { results
 * (one per candidate: the Comet's plan on its first candidate, IN_COMET_PLAN / NOT_IN_PLAN on the others), timing }.
 * Never throws. settings: keeperCascadeSettings (bidShareBps, minNetProfitWei, maxTxCostCapWei).
 */
export function createCompoundV3ExecPlanner({ executors = new Map(), settings, clock = () => performance.now() }) {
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
      if (!venue || !MORPHO_BLUE[chainId]) throw refuse("CHAIN_UNSUPPORTED", `no verified venue for chain ${String(chainId).slice(0, 12)}`);
      const shared = [{ target: venue.router, fn: UFN.factory }, { target: venue.quoter, fn: UFN.factory }, ...(executor ? [{ target: executor, fn: UFN.operator }] : [])];
      const sfItems = (g) => [
        ...["storeFrontPriceFactor", "targetReserves", "getReserves", "baseScale"].map((k) => ({ target: g.comet, fn: FN[k] })),
        { target: g.comet, fn: FN.getPrice, args: [g.baseFeed] }, { target: g.baseToken, fn: FN.balanceOf, args: [MORPHO_BLUE[chainId]] },
        ...g.assets.flatMap((x) => [
          { target: g.comet, fn: FN.getPrice, args: [x.priceFeed] }, { target: g.comet, fn: FN.getCollateralReserves, args: [x.asset] },
          { target: g.comet, fn: FN.quoteCollateral, args: [x.asset, QUOTE_PROBE_BASE] },
        ]),
      ];
      const opts = { mismatchCode: "QUOTE_STATE_MISMATCH" };
      // STOREFRONT: one parallel round (shared wiring + every Comet's state)
      const [s, ...sf] = await Promise.allSettled([quorum.callMany(shared, opts), ...groups.map((g) => quorum.callMany(sfItems(g), opts))]);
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
      // QUOTE: one parallel round; one batch per leg (its fee tiers): a large quote crosses many ticks, and 30M gas does
      // not hold ~100 of them (live). A batch the providers disagree on refuses that Comet (QUOTE_STATE_MISMATCH).
      const t1 = clock();
      const qs = await Promise.all(groups.map((g, i) => (plans[i] ? Promise.allSettled(plans[i].legs.map((leg) => quorum.callMany(UNIV3_FEE_TIERS.map((f) => ({
        target: venue.quoter, fn: UFN.quote, args: [leg.asset, g.baseToken, leg.collateralOut, f, 0n],
      })), opts))) : null)));
      if (plans.some(Boolean)) Object.assign(timing, { quoteMs: clock() - t1, execRounds: 2 });
      // SIMULATE + PRICE: one parallel round (every planned Comet on every pinned provider)
      const t2 = clock();
      let simulated = false;
      await Promise.all(groups.map(async (g, i) => {
        if (!plans[i]) return;
        try {
          const mismatch = qs[i].find((r) => r.status === "rejected" && r.reason?.code === "QUOTE_STATE_MISMATCH");
          if (mismatch) throw mismatch.reason;
          const quote = bestLeg(plans[i], qs[i]);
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
    return { results, timing };
  };
}

/** The armed runner's view: every SIMULATED_READY signer plan in one Compound discovery status (chains in order). */
export function compoundV3LivePlans(status) {
  return (status?.chains ?? []).flatMap((ch) => (ch.candidates ?? []).map((c) => c.execution?.livePlan).filter(Boolean));
}

/**
 * APEX Wave 17-C — Sky / MakerDAO Dog.bark() & Clipper.redo() Keeper (Pure Lane A).
 *
 * Architecture:
 *   - Zero smart contracts, zero flash loans, zero trading collateral.
 *   - Evaluates exact Maker/Sky kick bounties (`tip + chip * tab` in 1e45 RAD precision) for:
 *       1. `Dog.bark(bytes32 ilk, address urn, address kpr)` on unsafe vaults (`ink * spot < art * rate`)
 *          within available `Dog.Hole - Dog.Dirt` and per-ilk `hole - dirt` debt-auction capacity.
 *       2. `Clipper.redo(uint256 id, address kpr)` on active Dutch auctions needing reset because
 *          elapsed time `block.timestamp - sale.tic > tail` (strict, as in Clipper.status) OR price dropped below
 *          `top * cusp / RAY` (or `Clipper.getStatus(id).needsRedo == true`). The redo incentive is only paid when
 *          `tab >= chost && lot * feedPrice >= chost` (dusty auctions pay $0, so they are never sent).
 *   - Batches state reads via Multicall3 and dry-run simulates profitable triggers with `eth_call`
 *     and `eth_estimateGas`. Strictly read-only in Lane A.
 */

import {
  BPS,
  MULTICALL3_ADDRESS,
  RAD,
  RAY,
  WAD,
  ZERO_ADDRESS,
  decodeAddressAt,
  decodeBoolAt,
  decodeRevertReason,
  decodeAggregate3,
  decodeUint256At,
  encodeAggregate3,
  encodeCall,
  errText,
  formatBigIntDecimal,
  isValidAddress,
  isValidBytes32,
  mapLimit,
  mulDivDown,
  mulDivUp,
  normalizeAddress,
  assertPriceOnScanBlock,
  openScan,
  padAddress,
  padBytes32,
  padUint256,
  parseDecimalToBigInt,
  SCAN_SIM_CONCURRENCY,
  simulateCallAndGas,
  stringToBytes32Hex,
  weiToUsdWadCeil,
} from "./evm_rpc.mjs";

// Verified exact Keccak-256 4-byte selectors for MakerDAO / Sky DSS Liquidation 2.0
export const SKY_SELECTORS = Object.freeze({
  dogBark: "0xed998908",       // Dog.bark(bytes32,address,address) -> uint256
  dogIlks: "0xd9638d36",       // Dog.ilks(bytes32) -> (address clip, uint256 chop, uint256 hole, uint256 dirt)
  dogHole: "0xaf7cfeb1",       // Dog.Hole() -> uint256 (RAD)
  dogDirt: "0xeda6e121",       // Dog.Dirt() -> uint256 (RAD)
  vatIlks: "0xd9638d36",       // Vat.ilks(bytes32) -> (uint256 Art, uint256 rate, uint256 spot, uint256 line, uint256 dust)
  vatUrns: "0x2424be5c",       // Vat.urns(bytes32,address) -> (uint256 ink, uint256 art)
  clipperSales: "0xb5f522f7",  // Clipper.sales(uint256) -> (uint256 pos, uint256 tab, uint256 lot, address usr, uint96 tic, uint256 top)
  // Wave 58 fix: the external view is getStatus(uint256) (0x5c622a0e); status(uint256) (0x42d21ef7) is internal
  clipperStatus: "0x5c622a0e", // Clipper.getStatus(uint256) -> (bool needsRedo, uint256 price, uint256 lot, uint256 tab)
  clipperGetStatus: "0x5c622a0e",
  clipperChost: "0xba2cdc75",  // Clipper.chost() -> uint256 (RAD; ilk dust * chop, refreshed by upchost())
  clipperIlk: "0xc5ce281e",    // Clipper.ilk() -> bytes32
  clipperList: "0x0f560cd7",   // Clipper.list() -> uint256[] (active auction ids)
  clipperCount: "0x06661abd",  // Clipper.count() -> uint256
  spotterIlks: "0xd9638d36",   // Spotter.ilks(bytes32) -> (address pip, uint256 mat)
  spotterPoke: "0x1504460f",   // Spotter.poke(bytes32) (permissionless: writes Vat.ilks(ilk).spot from the ilk's pip)
  clipperRedo: "0xd843416d",   // Clipper.redo(uint256,address)
  clipperTip: "0x2755cd2d",    // Clipper.tip() -> uint256 (RAD)
  clipperChip: "0xb61500e4",   // Clipper.chip() -> uint256 (WAD)
  clipperTail: "0x13d8c840",   // Clipper.tail() -> uint256 (seconds)
  clipperCusp: "0x49ed5931",   // Clipper.cusp() -> uint256 (RAY)
});

export const DEFAULT_BARK_GAS_UNITS = 450_000n;
export const DEFAULT_REDO_GAS_UNITS = 250_000n;
export const DEFAULT_GAS_BUFFER_BPS = 11_500n;

/** Normalize either a bytes32 hex ilk or an ASCII ilk name like "ETH-A" into 0x + 64 hex. */
export function resolveIlkBytes32(ilk) {
  if (isValidBytes32(ilk)) return ilk.toLowerCase();
  if (typeof ilk === "string" && ilk.length > 0 && ilk.length <= 32 && !ilk.startsWith("0x")) {
    return stringToBytes32Hex(ilk);
  }
  throw new RangeError(`invalid Sky/Maker ilk identifier: ${String(ilk).slice(0, 40)}`);
}

export function encodeDogBark(ilk, urn, kpr) {
  const ilkHex = resolveIlkBytes32(ilk);
  return encodeCall(SKY_SELECTORS.dogBark, padBytes32(ilkHex), padAddress(urn), padAddress(kpr));
}

export function encodeClipperRedo(auctionId, kpr) {
  return encodeCall(SKY_SELECTORS.clipperRedo, padUint256(auctionId), padAddress(kpr));
}

export function encodeSpotterPoke(ilk) {
  return encodeCall(SKY_SELECTORS.spotterPoke, padBytes32(resolveIlkBytes32(ilk)));
}

/**
 * EARN-2/EARN-8 (R-072 fix 3): one atomic Multicall3.aggregate3 tx = [Spotter.poke(ilk), Dog.bark(...)], poke first, both
 * allowFailure=false (a failed poke or a still-safe vault reverts the whole tx). Multicall3 is msg.sender of both calls;
 * Dog.bark pays `kpr`, so the bounty still goes to the beneficiary. No APEX contract is involved.
 */
export function encodeSkyPokeBark({ spotter, dog, ilk, barkData }) {
  return encodeAggregate3([
    { target: normalizeAddress(spotter, "spotter"), allowFailure: false, callData: encodeSpotterPoke(ilk) },
    { target: normalizeAddress(dog, "dog"), allowFailure: false, callData: barkData },
  ]);
}

/**
 * Exact MakerDAO/Sky Clipper kick/redo bounty in RAD (1e45):
 *   coin = tip + wmul(tab, chip) = tip + (tab * chip) / WAD
 */
export function computeKickBountyRad({ tipRad, chipWad, tabRad }) {
  const tip = BigInt(tipRad);
  const chip = BigInt(chipWad);
  const tab = BigInt(tabRad);
  if (tip < 0n || tab < 0n || chip < 0n || chip > WAD) {
    throw new RangeError("computeKickBountyRad requires tip >= 0, tab >= 0, 0 <= chip <= WAD");
  }
  const chipRad = mulDivDown(tab, chip, WAD);
  const totalRad = tip + chipRad;
  return {
    tipRad: tip,
    chipRad,
    totalRad,
    tipDaiWad: tip / RAY,
    chipDaiWad: chipRad / RAY,
    totalDaiWad: totalRad / RAY,
  };
}

/** Convert 1e45 RAD (DAI/USDS internal accounting) to 1e18 USD-WAD, flooring conservatively. */
export function radToUsdWadFloor(rad, stablePriceUsdWad = WAD) {
  const r = BigInt(rad);
  const px = BigInt(stablePriceUsdWad);
  if (r < 0n || px <= 0n) throw new RangeError("radToUsdWadFloor requires rad >= 0 and price > 0");
  return mulDivDown(r, px, RAD);
}

/**
 * Decode Clipper.sales(uint256) return data (6 ABI words):
 *   (uint256 pos, uint256 tab, uint256 lot, address usr, uint96 tic, uint256 top)
 */
export function decodeClipperSale(hex) {
  const pos = decodeUint256At(hex, 0);
  const tabRad = decodeUint256At(hex, 1);
  const lotWad = decodeUint256At(hex, 2);
  const usr = decodeAddressAt(hex, 3);
  const tic = decodeUint256At(hex, 4);
  const topRay = decodeUint256At(hex, 5);
  if (tic >= 1n << 96n) {
    throw new RangeError(`Clipper sale.tic exceeds uint96: ${tic}`);
  }
  return { pos, tabRad, lotWad, usr, tic, topRay };
}

/**
 * Pure BigInt evaluator for a Sky/Maker `Dog.bark(ilk, urn, kpr)` liquidation trigger.
 */
export function evaluateSkyBark({
  ilkLabel,
  ilkBytes32,
  urn,
  inkWad,
  artWad,
  rateRay,
  spotRay,
  chopWad,
  dogHoleRad,
  dogDirtRad,
  ilkHoleRad,
  ilkDirtRad,
  tipRad,
  chipWad,
  gasUnits = DEFAULT_BARK_GAS_UNITS,
  baseFeeWei,
  priorityFeeWei = 0n,
  maxBaseFeeWei = null,
  maxTxGas = 1_500_000n,
  ethPriceUsdWad,
  stablePriceUsdWad = WAD,
  minProfitUsdWad = parseDecimalToBigInt("5.00", 18),
  allowPartialHole = true,
  dustRad = null,
}) {
  const urnAddr = normalizeAddress(urn, "urn");
  const ilkHex = resolveIlkBytes32(ilkBytes32 || ilkLabel);
  const ink = BigInt(inkWad);
  const art = BigInt(artWad);
  const rate = BigInt(rateRay);
  const spot = BigInt(spotRay);
  const chop = BigInt(chopWad);
  const dogHole = BigInt(dogHoleRad);
  const dogDirt = BigInt(dogDirtRad);
  const ilkHole = BigInt(ilkHoleRad);
  const ilkDirt = BigInt(ilkDirtRad);
  const gasU = BigInt(gasUnits);
  const baseFee = BigInt(baseFeeWei);
  const prioFee = BigInt(priorityFeeWei);
  const ethPx = BigInt(ethPriceUsdWad);
  const minProfit = BigInt(minProfitUsdWad);

  if (ink < 0n || art < 0n || rate < 0n || spot < 0n || chop < WAD || gasU <= 0n || baseFee < 0n || prioFee < 0n || ethPx <= 0n) {
    throw new RangeError("evaluateSkyBark received invalid negative or out-of-range parameter");
  }

  const effectiveGasPriceWei = baseFee + prioFee;
  const gasCostWei = gasU * effectiveGasPriceWei;
  const gasCostUsdWad = weiToUsdWadCeil(gasCostWei, ethPx);

  if (art === 0n) {
    return {
      keeper: "sky_dog_bark",
      ilk: ilkLabel || ilkHex,
      ilkBytes32: ilkHex,
      urn: urnAddr,
      action: "SKIP",
      executable: false,
      skipReason: "VAULT_NO_DEBT",
      zeroCollateralRequired: true,
      zeroFlashLoanRequired: true,
      gasCostUsdWad,
      gasCostUsd: formatBigIntDecimal(gasCostUsdWad, 18, 6),
    };
  }
  if (rate === 0n || spot === 0n) {
    return {
      keeper: "sky_dog_bark",
      ilk: ilkLabel || ilkHex,
      ilkBytes32: ilkHex,
      urn: urnAddr,
      action: "SKIP",
      executable: false,
      skipReason: "INVALID_VAT_ILK_STATE",
      zeroCollateralRequired: true,
      zeroFlashLoanRequired: true,
      gasCostUsdWad,
      gasCostUsd: formatBigIntDecimal(gasCostUsdWad, 18, 6),
    };
  }

  // Exact Maker Vat/Dog unsafe condition: mul(ink, spot) < mul(art, rate) (both in RAD = 1e45)
  const collateralRad = ink * spot;
  const debtRad = art * rate;
  const healthFactorWad = (collateralRad * WAD) / debtRad;
  const unsafe = collateralRad < debtRad;

  const globalRoomRad = dogHole > dogDirt ? dogHole - dogDirt : 0n;
  const ilkRoomRad = ilkHole > ilkDirt ? ilkHole - ilkDirt : 0n;
  const availableHoleRad = globalRoomRad < ilkRoomRad ? globalRoomRad : ilkRoomRad;

  // Liquidation tab including penalty chop: tab = (art * rate * chop) / WAD (in RAD)
  const fullTabRad = mulDivDown(debtRad, chop, WAD);
  const holeExceeded = fullTabRad > availableHoleRad;
  const effectiveTabRad = allowPartialHole && holeExceeded ? availableHoleRad : fullTabRad;
  // Dog.bark partial liquidation: dart = room / rate / chop must clear the ilk dust (else "Dog/dusty-auction...").
  const partialDebtRad = allowPartialHole && holeExceeded ? mulDivDown(availableHoleRad, WAD, chop) : debtRad;
  const dustyPartial = allowPartialHole && holeExceeded && dustRad != null && partialDebtRad < BigInt(dustRad);

  const bounty = computeKickBountyRad({ tipRad, chipWad, tabRad: effectiveTabRad });
  const tipUsdWad = radToUsdWadFloor(bounty.tipRad, stablePriceUsdWad);
  const chipUsdWad = radToUsdWadFloor(bounty.chipRad, stablePriceUsdWad);
  const grossRewardUsdWad = radToUsdWadFloor(bounty.totalRad, stablePriceUsdWad);
  const netProfitUsdWad = grossRewardUsdWad - gasCostUsdWad;

  let skipReason = null;
  if (!unsafe) {
    skipReason = "VAULT_HEALTHY_CANNOT_BARK";
  } else if (availableHoleRad === 0n || (!allowPartialHole && holeExceeded)) {
    skipReason = "DOG_HOLE_CAPACITY_EXCEEDED";
  } else if (dustyPartial) {
    skipReason = "DUSTY_PARTIAL_LIQUIDATION";
  } else if (maxBaseFeeWei != null && baseFee > BigInt(maxBaseFeeWei)) {
    skipReason = "BASE_FEE_ABOVE_CAP";
  } else if (gasU > BigInt(maxTxGas)) {
    skipReason = "TX_GAS_ABOVE_CAP";
  } else if (netProfitUsdWad <= 0n) {
    skipReason = "KICK_BOUNTY_BELOW_GAS";
  } else if (netProfitUsdWad < minProfit) {
    skipReason = "BELOW_MIN_NET_PROFIT_HURDLE";
  }

  const executable = skipReason === null;
  return {
    keeper: "sky_dog_bark",
    ilk: ilkLabel || ilkHex,
    ilkBytes32: ilkHex,
    urn: urnAddr,
    action: executable ? "EXECUTABLE" : "SKIP",
    executable,
    skipReason,
    zeroCollateralRequired: true,
    zeroFlashLoanRequired: true,
    healthFactorWad,
    healthFactor: formatBigIntDecimal(healthFactorWad, 18, 6),
    tabRad: effectiveTabRad.toString(),
    partialHole: allowPartialHole && holeExceeded,
    tabUsd: formatBigIntDecimal(radToUsdWadFloor(effectiveTabRad, stablePriceUsdWad), 18, 2),
    availableHoleUsd: formatBigIntDecimal(radToUsdWadFloor(availableHoleRad, stablePriceUsdWad), 18, 2),
    tipUsdWad,
    tipUsd: formatBigIntDecimal(tipUsdWad, 18, 6),
    chipUsdWad,
    chipUsd: formatBigIntDecimal(chipUsdWad, 18, 6),
    grossRewardUsdWad,
    grossRewardUsd: formatBigIntDecimal(grossRewardUsdWad, 18, 6),
    gasUnits: gasU.toString(),
    gasCostWei: gasCostWei.toString(),
    gasCostUsdWad,
    gasCostUsd: formatBigIntDecimal(gasCostUsdWad, 18, 6),
    netProfitUsdWad,
    netProfitUsd: formatBigIntDecimal(netProfitUsdWad, 18, 6),
  };
}

/**
 * Pure BigInt evaluator for a Sky/Maker `Clipper.redo(id, kpr)` stale/expired Dutch auction reset.
 * Triggers when elapsed time `blockTimestampS - tic > tailS` (strict, exactly Clipper.status) OR
 * `currentPriceRay * RAY < topRay * cuspRay` OR on-chain `statusNeedsRedo === true`.
 * The keeper incentive (`tip + chip * tab`) is only paid when `tab >= chost && lot * feedPrice >= chost`
 * (Clipper.redo); an unknown `chostRad` (or unknown `feedPriceRay` while `chost > 0`) fails closed.
 */
export function evaluateClipperRedo({
  ilkLabel,
  clipperAddress,
  auctionId,
  tabRad,
  lotWad,
  ticS,
  topRay,
  blockTimestampS,
  tailS,
  cuspRay,
  currentPriceRay = null,
  statusNeedsRedo = null,
  tipRad,
  chipWad,
  gasUnits = DEFAULT_REDO_GAS_UNITS,
  baseFeeWei,
  priorityFeeWei = 0n,
  maxBaseFeeWei = null,
  maxTxGas = 1_500_000n,
  ethPriceUsdWad,
  stablePriceUsdWad = WAD,
  minProfitUsdWad = parseDecimalToBigInt("5.00", 18),
  chostRad = null,
  feedPriceRay = null,
}) {
  const clipAddr = normalizeAddress(clipperAddress, "clipper");
  const idBig = BigInt(auctionId);
  const tab = BigInt(tabRad);
  const lot = BigInt(lotWad);
  const tic = BigInt(ticS);
  const top = BigInt(topRay);
  const blockTs = BigInt(blockTimestampS);
  const tail = BigInt(tailS);
  const cusp = BigInt(cuspRay);
  const gasU = BigInt(gasUnits);
  const baseFee = BigInt(baseFeeWei);
  const prioFee = BigInt(priorityFeeWei);
  const ethPx = BigInt(ethPriceUsdWad);
  const minProfit = BigInt(minProfitUsdWad);

  if (idBig <= 0n || tab < 0n || lot < 0n || tic < 0n || top < 0n || blockTs < 0n || tail < 0n || cusp < 0n || gasU <= 0n || ethPx <= 0n) {
    throw new RangeError("evaluateClipperRedo received invalid parameter");
  }

  const effectiveGasPriceWei = baseFee + prioFee;
  const gasCostWei = gasU * effectiveGasPriceWei;
  const gasCostUsdWad = weiToUsdWadCeil(gasCostWei, ethPx);

  if (tab === 0n || lot === 0n || tic === 0n) {
    return {
      keeper: "sky_clipper_redo",
      ilk: ilkLabel || clipAddr,
      clipperAddress: clipAddr,
      auctionId: idBig.toString(),
      action: "SKIP",
      executable: false,
      needsRedo: false,
      redoTrigger: null,
      skipReason: "AUCTION_INACTIVE",
      zeroCollateralRequired: true,
      zeroFlashLoanRequired: true,
      gasCostUsdWad,
      gasCostUsd: formatBigIntDecimal(gasCostUsdWad, 18, 6),
    };
  }

  if (tic > blockTs) {
    return {
      keeper: "sky_clipper_redo",
      ilk: ilkLabel || clipAddr,
      clipperAddress: clipAddr,
      auctionId: idBig.toString(),
      action: "SKIP",
      executable: false,
      needsRedo: false,
      redoTrigger: null,
      skipReason: "FUTURE_AUCTION_TIMESTAMP",
      zeroCollateralRequired: true,
      zeroFlashLoanRequired: true,
      gasCostUsdWad,
      gasCostUsd: formatBigIntDecimal(gasCostUsdWad, 18, 6),
    };
  }

  const elapsedS = blockTs - tic;
  const tailExpired = tail > 0n && elapsedS > tail; // Clipper.status: block.timestamp - tic > tail
  const curPx = currentPriceRay != null ? BigInt(currentPriceRay) : null;
  if (curPx != null && curPx < 0n) throw new RangeError("currentPriceRay must be non-negative");
  // Exact Maker Clipper cusp check: rdiv(price, top) < cusp <=> price * RAY < top * cusp
  const cuspBreached = curPx != null && top > 0n && cusp > 0n && curPx * RAY < top * cusp;
  const needsRedo = tailExpired || cuspBreached || statusNeedsRedo === true;

  let redoTrigger = null;
  if (tailExpired && cuspBreached) redoTrigger = "TAIL_AND_CUSP";
  else if (tailExpired) redoTrigger = "TAIL_EXPIRED";
  else if (cuspBreached) redoTrigger = "CUSP_BREACHED";
  else if (statusNeedsRedo === true) redoTrigger = "ONCHAIN_STATUS_NEEDS_REDO";

  // Clipper.redo chost gate: incentive only when tab >= chost && lot * feedPrice >= chost (all RAD)
  const chost = chostRad != null ? BigInt(chostRad) : null;
  const feedPx = feedPriceRay != null ? BigInt(feedPriceRay) : null;
  if ((chost != null && chost < 0n) || (feedPx != null && feedPx < 0n)) throw new RangeError("chostRad / feedPriceRay must be non-negative");
  let chostStatus;
  if (chost === null) chostStatus = "CHOST_UNVERIFIED";
  else if (chost === 0n) chostStatus = "OK";
  else if (feedPx === null) chostStatus = "FEED_PRICE_UNVERIFIED";
  else if (tab < chost || lot * feedPx < chost) chostStatus = "DUSTY_AUCTION_NO_INCENTIVE";
  else chostStatus = "OK";
  const incentivePaid = chostStatus === "OK";

  const bounty = incentivePaid ? computeKickBountyRad({ tipRad, chipWad, tabRad: tab }) : { tipRad: 0n, chipRad: 0n, totalRad: 0n };
  const tipUsdWad = radToUsdWadFloor(bounty.tipRad, stablePriceUsdWad);
  const chipUsdWad = radToUsdWadFloor(bounty.chipRad, stablePriceUsdWad);
  const grossRewardUsdWad = radToUsdWadFloor(bounty.totalRad, stablePriceUsdWad);
  const netProfitUsdWad = grossRewardUsdWad - gasCostUsdWad;

  let skipReason = null;
  if (!needsRedo) {
    skipReason = "AUCTION_NOT_ELIGIBLE_FOR_REDO";
  } else if (chostStatus === "DUSTY_AUCTION_NO_INCENTIVE") {
    skipReason = "DUSTY_AUCTION_NO_INCENTIVE";
  } else if (chostStatus !== "OK") {
    skipReason = `${chostStatus}_FAIL_CLOSED`;
  } else if (maxBaseFeeWei != null && baseFee > BigInt(maxBaseFeeWei)) {
    skipReason = "BASE_FEE_ABOVE_CAP";
  } else if (gasU > BigInt(maxTxGas)) {
    skipReason = "TX_GAS_ABOVE_CAP";
  } else if (netProfitUsdWad <= 0n) {
    skipReason = "KICK_BOUNTY_BELOW_GAS";
  } else if (netProfitUsdWad < minProfit) {
    skipReason = "BELOW_MIN_NET_PROFIT_HURDLE";
  }

  const executable = skipReason === null;
  return {
    keeper: "sky_clipper_redo",
    ilk: ilkLabel || clipAddr,
    clipperAddress: clipAddr,
    auctionId: idBig.toString(),
    action: executable ? "EXECUTABLE" : "SKIP",
    executable,
    needsRedo,
    redoTrigger,
    elapsedS: elapsedS.toString(),
    tailS: tail.toString(),
    chostStatus,
    chostRad: chost === null ? null : chost.toString(),
    skipReason,
    zeroCollateralRequired: true,
    zeroFlashLoanRequired: true,
    tabRad: tab.toString(),
    tabUsd: formatBigIntDecimal(radToUsdWadFloor(tab, stablePriceUsdWad), 18, 2),
    tipUsdWad,
    tipUsd: formatBigIntDecimal(tipUsdWad, 18, 6),
    chipUsdWad,
    chipUsd: formatBigIntDecimal(chipUsdWad, 18, 6),
    grossRewardUsdWad,
    grossRewardUsd: formatBigIntDecimal(grossRewardUsdWad, 18, 6),
    gasUnits: gasU.toString(),
    gasCostWei: gasCostWei.toString(),
    gasCostUsdWad,
    gasCostUsd: formatBigIntDecimal(gasCostUsdWad, 18, 6),
    netProfitUsdWad,
    netProfitUsd: formatBigIntDecimal(netProfitUsdWad, 18, 6),
  };
}

/** Decode an ABI `uint256[]` return (`list()`), failing closed on malformed / oversized payloads. */
export function decodeUint256Array(hex, { maxLen = 10_000 } = {}) {
  if (typeof hex !== "string" || !/^0x([0-9a-fA-F]{64})+$/.test(hex)) throw new TypeError("uint256[] return must be 32-byte words");
  const offset = decodeUint256At(hex, 0);
  if (offset % 32n !== 0n) throw new TypeError("uint256[] offset misaligned");
  const lenIdx = Number(offset / 32n);
  const len = decodeUint256At(hex, lenIdx);
  if (len > BigInt(maxLen)) throw new RangeError("uint256[] too long");
  const out = [];
  for (let i = 0; i < Number(len); i++) out.push(decodeUint256At(hex, lenIdx + 1 + i));
  return out;
}

export const SKY_DISCOVERY_MAX_CLIPPERS = 16;
export const SKY_DISCOVERY_MAX_AUCTIONS = 256;
export const SKY_DISCOVERY_DECODE_MAX = 10_000;

/**
 * Clipper.list() active-auction discovery for one clipper (read-only eth_call). Decodes up to `maxDecodeLen`
 * (default 10_000) so >256 active auctions during a liquidation wave never drop the whole clipper, then bounds
 * the returned list to `maxAuctions`. Returns `[{ ilk, clipper, auctionId }]` ready for `scanSkyBarkRedo({ auctions })`.
 */
export async function discoverClipperAuctions(
  rpc,
  { clipper, ilkLabel = null, blockTag = "latest", maxAuctions = 500, maxDecodeLen = SKY_DISCOVERY_DECODE_MAX } = {},
) {
  const clip = normalizeAddress(clipper, "clipper");
  const out = await rpc.eth_call({ to: clip, data: SKY_SELECTORS.clipperList }, blockTag);
  const decodeMax = Math.max(1, Math.floor(Number(maxDecodeLen)) || SKY_DISCOVERY_DECODE_MAX);
  const maxN = Number.isFinite(Number(maxAuctions)) && Number(maxAuctions) > 0 ? Math.floor(Number(maxAuctions)) : decodeMax;
  const ids = decodeUint256Array(out, { maxLen: decodeMax });
  return ids
    .filter((id) => id > 0n)
    .slice(0, maxN)
    .map((auctionId) => ({ ilk: ilkLabel ?? clip, ilkLabel: ilkLabel ?? clip, clipper: clip, auctionId }));
}

/**
 * R-027 Sky part: per-cycle, read-only auction discovery. `configuredClippers` (Map clipper -> ilk label | null) is the
 * owner's own Clipper.redo allowlist; discovery never widens it. (1) Dog.ilks(ilk).clip is read on chain for `ilks`:
 * a clipper the Dog points to that is not configured is returned in `skipped` (CLIPPER_NOT_CONFIGURED) and never listed.
 * (2) Clipper.list() runs on configured clippers only (at most 16); auctions are capped at `maxAuctions` (<= 256).
 */
export async function discoverSkyAuctions(rpc, { dogAddress = null, ilks = [], configuredClippers = new Map(), maxAuctions = 64, multicallAddress, expectedChainId = 1n } = {}) {
  // Discovery is a scan of its own: one verified endpoint, one block hash. It only proposes auction ids; the scan that
  // follows reads each auction again on its own verified endpoint and block before anything is decided.
  const scan = await openScan(rpc, { expectedChainId, requireBaseFee: false });
  const allowed = new Map();
  for (const [c, label] of configuredClippers) if (isValidAddress(c)) allowed.set(c.toLowerCase(), label ?? null);
  const skipped = [];
  const ilkRows = [];
  for (const ilk of new Set(ilks)) {
    try {
      const hex = resolveIlkBytes32(ilk);
      if (!ilkRows.some((r) => r.hex === hex)) ilkRows.push({ hex, label: String(ilk) });
    } catch {
      // an unparseable ilk label is not discoverable
    }
  }
  if (dogAddress && ilkRows.length > 0) {
    const dog = normalizeAddress(dogAddress, "dogAddress");
    const res = await scan.multicall3(
      ilkRows.map((r) => ({ target: dog, allowFailure: true, callData: encodeCall(SKY_SELECTORS.dogIlks, padBytes32(r.hex)) })),
      multicallAddress ? { multicallAddress } : {},
    );
    res.forEach((r, i) => {
      let clip = ZERO_ADDRESS;
      try {
        if (r?.success) clip = decodeAddressAt(r.returnData, 0);
      } catch {
        return;
      }
      if (clip === ZERO_ADDRESS) return;
      if (!allowed.has(clip)) skipped.push({ ilk: ilkRows[i].label, clipper: clip, reason: "CLIPPER_NOT_CONFIGURED" });
      else if (allowed.get(clip) === null) allowed.set(clip, ilkRows[i].label);
    });
  }
  const entries = [...allowed].slice(0, SKY_DISCOVERY_MAX_CLIPPERS);
  const settled = await Promise.allSettled(
    entries.map(([clipper, ilkLabel]) =>
      discoverClipperAuctions(scan, { clipper, ilkLabel, blockTag: scan.blockTag, maxAuctions: SKY_DISCOVERY_DECODE_MAX, maxDecodeLen: SKY_DISCOVERY_DECODE_MAX }),
    ),
  );
  const auctions = [];
  const errors = [];
  settled.forEach((s, i) => {
    if (s.status === "fulfilled") auctions.push(...s.value);
    else errors.push({ clipper: entries[i][0], error: errText(s.reason, 120) });
  });
  const cap = Math.max(1, Math.min(Math.floor(Number(maxAuctions)) || 1, SKY_DISCOVERY_MAX_AUCTIONS));
  return { auctions: auctions.slice(0, cap), truncated: auctions.length > cap, skipped, errors, clippersListed: entries.length };
}

/**
 * Unified RPC scanner for Sky/Maker `Dog.bark()` vaults and `Clipper.redo()` auctions.
 * Reads all state in batched Multicall3 calls and dry-run simulates every profitable trigger.
 */
export async function scanSkyBarkRedo({
  rpc,
  dogAddress,
  vatAddress,
  spotterAddress = null,
  keeperAddress = ZERO_ADDRESS,
  vaults = [],    // [{ ilk: "ETH-A" | bytes32, urn: address }]
  auctions = [],  // [{ ilk: "ETH-A", clipper: address, auctionId: bigint | number }]
  ethPriceUsdWad,
  ethPriceBlockHash = null, // the block ethPriceUsdWad was read at: must be this scan's block (keeper_runner always passes it)
  stablePriceUsdWad = WAD,
  expectedChainId = 1n,
  nowS = null, // null: the rpc client's own clock decides whether the head is fresh
  maxBlockAgeS = 30,
  minProfitUsdWad = parseDecimalToBigInt("5.00", 18),
  priorityFeeWei = 100_000_000n,
  maxBaseFeeWei = null,
  maxTxGas = 1_500_000n,
  gasBufferBps = DEFAULT_GAS_BUFFER_BPS,
  multicallAddress,
} = {}) {
  if (!rpc) throw new TypeError("scanSkyBarkRedo requires an rpc client");
  const ethPx = BigInt(ethPriceUsdWad);
  if (ethPx <= 0n) throw new RangeError("scanSkyBarkRedo requires ethPriceUsdWad > 0");
  const kprAddr = normalizeAddress(keeperAddress, "keeperAddress");

  // Round trip 1 opens the scan: the chain-id check and the head block of ONE endpoint leave together (a wrong chain
  // is CHAIN_ID_MISMATCH whatever else is wrong: a malformed block, a bad address below). Every multicall and
  // simulation below goes through `scan`: that endpoint only, pinned to that head's hash, never `latest`.
  const scan = await openScan(rpc, { expectedChainId, nowS, maxHeadAgeS: maxBlockAgeS });
  assertPriceOnScanBlock(scan, ethPriceBlockHash);
  const block = scan.block;
  const baseFeeWei = block.baseFeePerGas;
  const mcOpts = multicallAddress ? { multicallAddress } : {};
  const opportunities = [];
  const hasVaults = Array.isArray(vaults) && vaults.length > 0;
  const hasAuctions = Array.isArray(auctions) && auctions.length > 0;

  // A head that is not fresh decides nothing: every configured vault and auction is skipped, nothing is read.
  if (scan.staleReason) {
    const skip = (row) => ({ ...row, action: "SKIP", executable: false, skipReason: scan.staleReason, blockAgeS: scan.headAgeS, zeroCollateralRequired: true, zeroFlashLoanRequired: true });
    if (hasVaults) {
      normalizeAddress(dogAddress, "dogAddress"); // a bad configuration is reported as on a fresh head
      normalizeAddress(vatAddress, "vatAddress");
      opportunities.push(...vaults.map((v, idx) => skip({
        keeper: "sky_dog_bark",
        ilk: String(v.ilkLabel || v.ilk || `ilk_${idx}`),
        ilkBytes32: resolveIlkBytes32(v.ilkBytes32 || v.ilk),
        urn: normalizeAddress(v.urn, `vaults[${idx}].urn`),
      })));
    }
    if (hasAuctions) {
      opportunities.push(...auctions.map((a, idx) => skip({
        keeper: "sky_clipper_redo",
        ilk: String(a.ilkLabel || a.ilk || `clip_${idx}`),
        clipperAddress: normalizeAddress(a.clipper, `auctions[${idx}].clipper`),
        auctionId: BigInt(a.auctionId).toString(),
      })));
    }
  }

  // ----- Phase 1: Dog.bark() vault scans -----
  if (hasVaults && !scan.staleReason) {
    const dogAddr = normalizeAddress(dogAddress, "dogAddress");
    const vatAddr = normalizeAddress(vatAddress, "vatAddress");
    const spotterAddr = spotterAddress ? normalizeAddress(spotterAddress, "spotterAddress") : null;
    const mcAddr = normalizeAddress(multicallAddress ?? MULTICALL3_ADDRESS, "multicallAddress");
    const pokedSpots = new Map();
    // Post-poke Vat.ilks(ilk).spot, read lazily (only for vaults safe on the stored spot); null when unreadable.
    const pokedSpot = (ilkHex) => {
      if (!pokedSpots.has(ilkHex)) {
        pokedSpots.set(ilkHex, scan.multicall3([
          { target: spotterAddr, allowFailure: true, callData: encodeSpotterPoke(ilkHex) },
          { target: vatAddr, allowFailure: true, callData: encodeCall(SKY_SELECTORS.vatIlks, padBytes32(ilkHex)) },
        ], mcOpts).then((r) => (r[0]?.success && r[1]?.success ? decodeUint256At(r[1].returnData, 2) : null), () => null));
      }
      return pokedSpots.get(ilkHex);
    };
    const normVaults = vaults.map((v, idx) => ({
      ilkLabel: String(v.ilkLabel || v.ilk || `ilk_${idx}`),
      ilkHex: resolveIlkBytes32(v.ilkBytes32 || v.ilk),
      urn: normalizeAddress(v.urn, `vaults[${idx}].urn`),
    }));
    const uniqueIlks = [...new Set(normVaults.map((v) => v.ilkHex))];

    // Batch 1: Dog.Hole(), Dog.Dirt(), Dog.ilks(ilk), Vat.ilks(ilk), Vat.urns(ilk, urn)
    const calls1 = [
      { target: dogAddr, allowFailure: true, callData: SKY_SELECTORS.dogHole },
      { target: dogAddr, allowFailure: true, callData: SKY_SELECTORS.dogDirt },
    ];
    for (const ilkHex of uniqueIlks) {
      calls1.push(
        { target: dogAddr, allowFailure: true, callData: encodeCall(SKY_SELECTORS.dogIlks, padBytes32(ilkHex)) },
        { target: vatAddr, allowFailure: true, callData: encodeCall(SKY_SELECTORS.vatIlks, padBytes32(ilkHex)) },
      );
    }
    for (const v of normVaults) {
      calls1.push({
        target: vatAddr,
        allowFailure: true,
        callData: encodeCall(SKY_SELECTORS.vatUrns, padBytes32(v.ilkHex), padAddress(v.urn)),
      });
    }

    const res1 = await scan.multicall3(calls1, mcOpts);
    if (!res1[0]?.success || !res1[1]?.success) {
      for (const v of normVaults) {
        opportunities.push({
          keeper: "sky_dog_bark",
          ilk: v.ilkLabel,
          ilkBytes32: v.ilkHex,
          urn: v.urn,
          action: "SKIP",
          executable: false,
          skipReason: "DOG_GLOBAL_STATE_UNREADABLE",
          zeroCollateralRequired: true,
          zeroFlashLoanRequired: true,
        });
      }
    } else {
      const dogHoleRad = decodeUint256At(res1[0].returnData, 0);
      const dogDirtRad = decodeUint256At(res1[1].returnData, 0);

      const ilkMeta = new Map();
      const clippersToQuery = new Set();
      for (let i = 0; i < uniqueIlks.length; i++) {
        const ilkHex = uniqueIlks[i];
        const rDogIlk = res1[2 + i * 2];
        const rVatIlk = res1[2 + i * 2 + 1];
        if (!rDogIlk?.success || !rVatIlk?.success) {
          ilkMeta.set(ilkHex, { error: "ILK_STATE_UNREADABLE" });
          continue;
        }
        try {
          const clip = decodeAddressAt(rDogIlk.returnData, 0);
          const chopWad = decodeUint256At(rDogIlk.returnData, 1);
          const ilkHoleRad = decodeUint256At(rDogIlk.returnData, 2);
          const ilkDirtRad = decodeUint256At(rDogIlk.returnData, 3);
          const rateRay = decodeUint256At(rVatIlk.returnData, 1);
          const spotRay = decodeUint256At(rVatIlk.returnData, 2);
          const dustRad = decodeUint256At(rVatIlk.returnData, 4);
          if (clip === ZERO_ADDRESS || chopWad < WAD) {
            ilkMeta.set(ilkHex, { error: "ILK_NOT_CONFIGURED_IN_DOG" });
            continue;
          }
          ilkMeta.set(ilkHex, { clip, chopWad, ilkHoleRad, ilkDirtRad, rateRay, spotRay, dustRad });
          clippersToQuery.add(clip);
        } catch (err) {
          ilkMeta.set(ilkHex, { error: `MALFORMED_ILK_DATA: ${errText(err, 80)}` });
        }
      }

      // Batch 2: Clipper.tip() and Clipper.chip() for each unique clipper
      const clipperList = [...clippersToQuery];
      const clipperMeta = new Map();
      if (clipperList.length > 0) {
        const clipCalls = clipperList.flatMap((c) => [
          { target: c, allowFailure: true, callData: SKY_SELECTORS.clipperTip },
          { target: c, allowFailure: true, callData: SKY_SELECTORS.clipperChip },
        ]);
        const clipRes = await scan.multicall3(clipCalls, mcOpts);
        for (let i = 0; i < clipperList.length; i++) {
          const rTip = clipRes[i * 2];
          const rChip = clipRes[i * 2 + 1];
          if (!rTip?.success || !rChip?.success) {
            clipperMeta.set(clipperList[i], { error: "CLIPPER_INCENTIVES_UNREADABLE" });
            continue;
          }
          try {
            clipperMeta.set(clipperList[i], {
              tipRad: decodeUint256At(rTip.returnData, 0),
              chipWad: decodeUint256At(rChip.returnData, 0),
            });
          } catch (err) {
            clipperMeta.set(clipperList[i], { error: `MALFORMED_CLIPPER_DATA: ${errText(err, 80)}` });
          }
        }
      }

      const urnBaseIdx = 2 + uniqueIlks.length * 2;
      // Vaults evaluate and simulate concurrently (bounded); results keep the configured vault order.
      opportunities.push(...(await mapLimit(normVaults, SCAN_SIM_CONCURRENCY, async (v, i) => {
        const meta = ilkMeta.get(v.ilkHex);
        const rUrn = res1[urnBaseIdx + i];
        if (!meta || meta.error) {
          return {
            keeper: "sky_dog_bark",
            ilk: v.ilkLabel,
            ilkBytes32: v.ilkHex,
            urn: v.urn,
            action: "SKIP",
            executable: false,
            skipReason: meta?.error || "ILK_STATE_MISSING",
            zeroCollateralRequired: true,
            zeroFlashLoanRequired: true,
          };
        }
        const cMeta = clipperMeta.get(meta.clip);
        if (!cMeta || cMeta.error || !rUrn?.success) {
          return {
            keeper: "sky_dog_bark",
            ilk: v.ilkLabel,
            ilkBytes32: v.ilkHex,
            urn: v.urn,
            action: "SKIP",
            executable: false,
            skipReason: cMeta?.error || "URN_STATE_UNREADABLE",
            zeroCollateralRequired: true,
            zeroFlashLoanRequired: true,
          };
        }

        let inkWad;
        let artWad;
        try {
          inkWad = decodeUint256At(rUrn.returnData, 0);
          artWad = decodeUint256At(rUrn.returnData, 1);
        } catch (err) {
          return {
            keeper: "sky_dog_bark",
            ilk: v.ilkLabel,
            ilkBytes32: v.ilkHex,
            urn: v.urn,
            action: "SKIP",
            executable: false,
            skipReason: `MALFORMED_URN_DATA: ${errText(err, 80)}`,
            zeroCollateralRequired: true,
            zeroFlashLoanRequired: true,
          };
        }

        const evalArgs = {
          ilkLabel: v.ilkLabel,
          ilkBytes32: v.ilkHex,
          urn: v.urn,
          inkWad,
          artWad,
          rateRay: meta.rateRay,
          spotRay: meta.spotRay,
          chopWad: meta.chopWad,
          dogHoleRad,
          dogDirtRad,
          ilkHoleRad: meta.ilkHoleRad,
          ilkDirtRad: meta.ilkDirtRad,
          tipRad: cMeta.tipRad,
          chipWad: cMeta.chipWad,
          dustRad: meta.dustRad,
          baseFeeWei,
          priorityFeeWei,
          maxBaseFeeWei,
          maxTxGas,
          ethPriceUsdWad: ethPx,
          stablePriceUsdWad,
          minProfitUsdWad,
        };
        let pre = evaluateSkyBark(evalArgs);
        // EARN-2/EARN-8: a vault safe on the stored Vat.spot may be unsafe once Spotter.poke(ilk) writes the pip's
        // current price. Read the post-poke spot (poke then Vat.ilks in one read-only multicall) and, if it is unsafe
        // there, bark through [poke, bark] in one tx. Only the configured Spotter is ever poked.
        let poke = null;
        if (spotterAddr && pre.skipReason === "VAULT_HEALTHY_CANNOT_BARK") {
          const pokedSpotRay = await pokedSpot(v.ilkHex);
          if (pokedSpotRay !== null && pokedSpotRay > 0n && pokedSpotRay < meta.spotRay) {
            const pokedPre = evaluateSkyBark({ ...evalArgs, spotRay: pokedSpotRay });
            if (pokedPre.skipReason !== "VAULT_HEALTHY_CANNOT_BARK") {
              poke = { pokeRequired: true, spotterAddress: spotterAddr, storedSpotRay: meta.spotRay.toString(), pokedSpotRay: pokedSpotRay.toString() };
              pre = { ...pokedPre, ...poke };
            }
          }
        }

        if (!pre.executable) return pre;

        const callData = encodeDogBark(v.ilkHex, v.urn, kprAddr);
        const sendTx = poke
          ? { to: mcAddr, data: encodeSkyPokeBark({ spotter: spotterAddr, dog: dogAddr, ilk: v.ilkHex, barkData: callData }) }
          : { to: dogAddr, data: callData };
        const tx = { from: kprAddr, ...sendTx };
        let simGasRaw;
        let simAuctionId = null;
        try {
          const sim = await simulateCallAndGas(scan, tx); // eth_call + eth_estimateGas in one round trip
          const barkOut = poke ? (decodeAggregate3(sim.ret)[1]?.returnData ?? "0x") : sim.ret;
          if (barkOut !== "0x") simAuctionId = decodeUint256At(barkOut, 0).toString();
          simGasRaw = sim.gas;
        } catch (err) {
          const rev = err?.data ? decodeRevertReason(err.data) : errText(err, 120);
          return { ...pre, action: "SKIP", executable: false, skipReason: `SIMULATION_FAILED: ${rev}`, tx: { to: dogAddr, data: callData } };
        }

        // With a poke, the estimate covers poke + bark, so the profit gate pays for both.
        const bufferedGas = mulDivUp(simGasRaw, BigInt(gasBufferBps), BPS);
        const post = evaluateSkyBark({ ...evalArgs, ...(poke ? { spotRay: BigInt(poke.pokedSpotRay) } : {}), gasUnits: bufferedGas });

        return {
          ...post,
          ...(poke ?? {}),
          ...(poke ? { pokeBarkTx: sendTx } : {}),
          action: post.executable ? "SIMULATED_READY" : "SKIP",
          simulated: true,
          simAuctionId,
          simRawGasUnits: simGasRaw.toString(),
          simBufferedGasUnits: bufferedGas.toString(),
          tx: { to: dogAddr, data: callData },
        };
      })));
    }
  }

  // ----- Phase 2: Clipper.redo() stale/expired auction scans -----
  if (hasAuctions && !scan.staleReason) {
    const normAuctions = auctions.map((a, idx) => ({
      ilkLabel: String(a.ilkLabel || a.ilk || `clip_${idx}`),
      clipper: normalizeAddress(a.clipper, `auctions[${idx}].clipper`),
      auctionId: BigInt(a.auctionId),
    }));
    const uniqueClippers = [...new Set(normAuctions.map((a) => a.clipper))];

    const redoCalls = [];
    for (const c of uniqueClippers) {
      redoCalls.push(
        { target: c, allowFailure: true, callData: SKY_SELECTORS.clipperTip },
        { target: c, allowFailure: true, callData: SKY_SELECTORS.clipperChip },
        { target: c, allowFailure: true, callData: SKY_SELECTORS.clipperTail },
        { target: c, allowFailure: true, callData: SKY_SELECTORS.clipperCusp },
        { target: c, allowFailure: true, callData: SKY_SELECTORS.clipperChost },
        { target: c, allowFailure: true, callData: SKY_SELECTORS.clipperIlk },
      );
    }
    for (const a of normAuctions) {
      redoCalls.push(
        { target: a.clipper, allowFailure: true, callData: encodeCall(SKY_SELECTORS.clipperSales, padUint256(a.auctionId)) },
        { target: a.clipper, allowFailure: true, callData: encodeCall(SKY_SELECTORS.clipperStatus, padUint256(a.auctionId)) },
      );
    }

    const rRedo = await scan.multicall3(redoCalls, mcOpts);
    const clipParams = new Map();
    const PER_CLIPPER = 6;
    for (let i = 0; i < uniqueClippers.length; i++) {
      const base = i * PER_CLIPPER;
      if (!rRedo[base]?.success || !rRedo[base + 1]?.success || !rRedo[base + 2]?.success || !rRedo[base + 3]?.success) {
        clipParams.set(uniqueClippers[i], { error: "CLIPPER_PARAMS_UNREADABLE" });
        continue;
      }
      try {
        clipParams.set(uniqueClippers[i], {
          tipRad: decodeUint256At(rRedo[base].returnData, 0),
          chipWad: decodeUint256At(rRedo[base + 1].returnData, 0),
          tailS: decodeUint256At(rRedo[base + 2].returnData, 0),
          cuspRay: decodeUint256At(rRedo[base + 3].returnData, 0),
          chostRad: rRedo[base + 4]?.success ? decodeUint256At(rRedo[base + 4].returnData, 0) : null,
          ilkHex: rRedo[base + 5]?.success && rRedo[base + 5].returnData?.length >= 66 ? `0x${rRedo[base + 5].returnData.slice(2, 66)}` : null,
          feedPriceRay: null,
        });
      } catch (err) {
        clipParams.set(uniqueClippers[i], { error: `MALFORMED_CLIPPER_PARAMS: ${errText(err, 80)}` });
      }
    }

    // Feed price for the chost gate: Clipper.getFeedPrice() = pip / par; Vat.ilks(ilk).spot = feed / par / mat,
    // so feedPrice = spot * mat / RAY (needs Vat + Spotter addresses; otherwise chost > 0 fails closed).
    if (vatAddress && spotterAddress) {
      const vatAddr2 = normalizeAddress(vatAddress, "vatAddress");
      const spotterAddr = normalizeAddress(spotterAddress, "spotterAddress");
      const withIlk = uniqueClippers.filter((c) => clipParams.get(c)?.ilkHex && !clipParams.get(c)?.error);
      if (withIlk.length > 0) {
        const feedCalls = withIlk.flatMap((c) => [
          { target: vatAddr2, allowFailure: true, callData: encodeCall(SKY_SELECTORS.vatIlks, padBytes32(clipParams.get(c).ilkHex)) },
          { target: spotterAddr, allowFailure: true, callData: encodeCall(SKY_SELECTORS.spotterIlks, padBytes32(clipParams.get(c).ilkHex)) },
        ]);
        const rFeed = await scan.multicall3(feedCalls, mcOpts);
        withIlk.forEach((c, k) => {
          const rv = rFeed[k * 2];
          const rs = rFeed[k * 2 + 1];
          if (!rv?.success || !rs?.success) return;
          try {
            const spot = decodeUint256At(rv.returnData, 2);
            const mat = decodeUint256At(rs.returnData, 1);
            if (spot > 0n && mat > 0n) clipParams.get(c).feedPriceRay = mulDivDown(spot, mat, RAY);
          } catch {
            // leave feedPriceRay null -> chost gate fails closed
          }
        });
      }
    }

    const auctionBase = uniqueClippers.length * PER_CLIPPER;
    // Auctions evaluate and simulate concurrently (bounded); results keep the scanned auction order.
    opportunities.push(...(await mapLimit(normAuctions, SCAN_SIM_CONCURRENCY, async (a, i) => {
      const cp = clipParams.get(a.clipper);
      const rSale = rRedo[auctionBase + i * 2];
      const rStatus = rRedo[auctionBase + i * 2 + 1];

      if (!cp || cp.error || !rSale?.success) {
        return {
          keeper: "sky_clipper_redo",
          ilk: a.ilkLabel,
          clipperAddress: a.clipper,
          auctionId: a.auctionId.toString(),
          action: "SKIP",
          executable: false,
          skipReason: cp?.error || "CLIPPER_SALE_UNREADABLE",
          zeroCollateralRequired: true,
          zeroFlashLoanRequired: true,
        };
      }

      let sale;
      let statusNeedsRedo = null;
      let currentPriceRay = null;
      try {
        sale = decodeClipperSale(rSale.returnData);
        if (rStatus?.success && rStatus.returnData !== "0x") {
          statusNeedsRedo = decodeBoolAt(rStatus.returnData, 0);
          currentPriceRay = decodeUint256At(rStatus.returnData, 1);
        }
      } catch (err) {
        return {
          keeper: "sky_clipper_redo",
          ilk: a.ilkLabel,
          clipperAddress: a.clipper,
          auctionId: a.auctionId.toString(),
          action: "SKIP",
          executable: false,
          skipReason: `MALFORMED_AUCTION_DATA: ${errText(err, 80)}`,
          zeroCollateralRequired: true,
          zeroFlashLoanRequired: true,
        };
      }

      const pre = evaluateClipperRedo({
        ilkLabel: a.ilkLabel,
        clipperAddress: a.clipper,
        auctionId: a.auctionId,
        tabRad: sale.tabRad,
        lotWad: sale.lotWad,
        ticS: sale.tic,
        topRay: sale.topRay,
        blockTimestampS: block.timestamp,
        tailS: cp.tailS,
        cuspRay: cp.cuspRay,
        currentPriceRay,
        statusNeedsRedo,
        tipRad: cp.tipRad,
        chipWad: cp.chipWad,
        chostRad: cp.chostRad,
        feedPriceRay: cp.feedPriceRay,
        baseFeeWei,
        priorityFeeWei,
        maxBaseFeeWei,
        maxTxGas,
        ethPriceUsdWad: ethPx,
        stablePriceUsdWad,
        minProfitUsdWad,
      });

      if (!pre.executable) return pre;

      const callData = encodeClipperRedo(a.auctionId, kprAddr);
      const tx = { from: kprAddr, to: a.clipper, data: callData };
      let simGasRaw;
      try {
        simGasRaw = (await simulateCallAndGas(scan, tx)).gas; // eth_call + eth_estimateGas in one round trip
      } catch (err) {
        const rev = err?.data ? decodeRevertReason(err.data) : errText(err, 120);
        return { ...pre, action: "SKIP", executable: false, skipReason: `SIMULATION_FAILED: ${rev}`, tx: { to: a.clipper, data: callData } };
      }

      const bufferedGas = mulDivUp(simGasRaw, BigInt(gasBufferBps), BPS);
      const post = evaluateClipperRedo({
        ilkLabel: a.ilkLabel,
        clipperAddress: a.clipper,
        auctionId: a.auctionId,
        tabRad: sale.tabRad,
        lotWad: sale.lotWad,
        ticS: sale.tic,
        topRay: sale.topRay,
        blockTimestampS: block.timestamp,
        tailS: cp.tailS,
        cuspRay: cp.cuspRay,
        currentPriceRay,
        statusNeedsRedo,
        tipRad: cp.tipRad,
        chipWad: cp.chipWad,
        chostRad: cp.chostRad,
        feedPriceRay: cp.feedPriceRay,
        gasUnits: bufferedGas,
        baseFeeWei,
        priorityFeeWei,
        maxBaseFeeWei,
        maxTxGas,
        ethPriceUsdWad: ethPx,
        stablePriceUsdWad,
        minProfitUsdWad,
      });

      return {
        ...post,
        action: post.executable ? "SIMULATED_READY" : "SKIP",
        simulated: true,
        simRawGasUnits: simGasRaw.toString(),
        simBufferedGasUnits: bufferedGas.toString(),
        tx: { to: a.clipper, data: callData },
      };
    })));
  }

  return {
    keeper: "sky_bark_redo",
    chainId: scan.chainId.toString(),
    blockNumber: block.number.toString(),
    blockHash: block.hash,
    blockTimestampS: block.timestamp.toString(),
    baseFeeWei: baseFeeWei.toString(),
    scannedVaults: Array.isArray(vaults) ? vaults.length : 0,
    scannedAuctions: Array.isArray(auctions) ? auctions.length : 0,
    ready: opportunities.filter((o) => o.executable).length,
    opportunities,
  };
}

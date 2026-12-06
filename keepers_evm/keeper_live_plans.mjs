/**
 * APEX Wave 58 PR-B8 (Lane B) — keepers_evm live plans: direct-EOA, zero-contract keeper calls built from the
 * scanners' SIMULATED_READY opportunities (each was already eth_call'd + gas-estimated by the scanner this cycle; the
 * live session simulates the exact signed calldata again before signing).
 *
 *   Curve PegKeeperV2.update(address _beneficiary)        selector 0x1c1b8772 (simulated return must be > 0)
 *   Sky Dog.bark(bytes32 ilk, address urn, address kpr)    selector 0xed998908 (returns the auction id: must be > 0)
 *   Sky Clipper.redo(uint256 id, address kpr)              selector 0xd843416d (returns nothing: return must be empty)
 *   Sky Clipper.take(uint256 id, uint256 amt, uint256 max, address who, bytes data)  owner-configured exchange-callee
 *     takes only (KEEPER_SKY_TAKES_JSON); the callee's own on-chain minProfit makes a losing take revert (returns
 *     nothing: return must be empty)
 *
 * Every plan carries `checkReturn(ret)`: the live session refuses the plan when the simulated return of the exact signed
 * calldata is not the shape the target function returns. A call to an address without code "succeeds" with an empty
 * return, so bark (which returns a word) is refused there outright; for redo / take, which return nothing on success, the
 * check refuses any return data (not a Clipper), and code at the Clipper is what the scanner decoded at the scan block
 * (tip / chip / sales are non-empty words only a deployed Clipper returns).
 *
 * expectedProfitWei is the scanner's gross reward converted at the cycle's live Chainlink ETH/USD reading; the session
 * refuses any plan whose reward does not clear the worst-case gas cost (gasLimit x maxFeePerGas) by a positive margin.
 */

import { encodeClipperRedo, encodeClipperTake, encodeDogBark, encodePegKeeperUpdate } from "./executor_v3_encoder.mjs";
import { LiveSignerError, isValidAddress, parseUrlList } from "./evm_live_signer.mjs";

const lc = (s) => String(s ?? "").toLowerCase();
const WAD = 10n ** 18n;

/** The live-config spec of keepers_evm (Ethereum mainnet keepers; Avantis on Base stays dry-run). */
export function keeperLiveSpec(env = {}) {
  return {
    botId: "keepers_evm",
    prefix: "KEEPER",
    armedKey: "KEEPER_LIVE_ARMED",
    defaultChainIds: [1],
    fallbackRpcUrls: (cid) => (cid === 1 ? parseUrlList(env.KEEPER_ETH_RPC_URLS || env.KEEPER_ETH_RPC_URL) : cid === 8453 ? parseUrlList(env.KEEPER_BASE_RPC_URLS || env.KEEPER_BASE_RPC_URL) : []),
    requiresV3: () => false,
    capDefaults: (cid) => (cid === 1
      ? { maxFeeGwei: env.KEEPER_ETH_MAX_GAS_GWEI || "50", maxPriorityGwei: env.KEEPER_ETH_MAX_PRIORITY_GWEI || "2" }
      : cid === 8453 ? { maxFeeGwei: env.KEEPER_BASE_MAX_GAS_GWEI || "1", maxPriorityGwei: env.KEEPER_BASE_MAX_PRIORITY_GWEI || "0.05" } : {}),
    gasAsset: () => "ETH",
  };
}

/** The address that receives keeper bounties: KEEPER_BENEFICIARY_ADDRESS when it is a valid non-zero address, else the signer. */
export function resolveKeeperBeneficiary(env, signerAddress) {
  const raw = String(env?.KEEPER_BENEFICIARY_ADDRESS ?? "").trim();
  return raw && isValidAddress(raw) ? lc(raw) : lc(signerAddress);
}

const toBig = (v) => (typeof v === "bigint" ? v : BigInt(String(v)));

function uint256Positive(ret) {
  if (typeof ret !== "string" || !/^0x[0-9a-fA-F]{64}/.test(ret)) return "NO_RETURN_VALUE";
  return BigInt(ret.slice(0, 66)) > 0n ? null : "ZERO_CALLER_PROFIT";
}

/** Dog.bark returns the new auction id: exactly one word, > 0 (an address without code returns nothing). */
function barkAuctionId(ret) {
  if (typeof ret !== "string" || !/^0x[0-9a-fA-F]{64}$/.test(ret)) return "NO_AUCTION_ID";
  return BigInt(ret) > 0n ? null : "ZERO_AUCTION_ID";
}

/** Clipper.redo / Clipper.take return nothing on success: any return data means the target is not a Clipper. */
function emptyReturn(ret) {
  return ret === "0x" ? null : "UNEXPECTED_RETURN_DATA";
}

/**
 * Convert the live uint256 return of PegKeeperV2.update(beneficiary) directly into native ETH wei (floor-rounded).
 * Uses the pool's exact rewardDecimals + rewardTokenPriceUsdWad + live Chainlink ethPriceUsdWad when present, falling
 * back to proportional scaling from the scan's simReturnedProfitRaw/estimatedCallerProfitRaw + grossRewardUsdWad.
 * A 1-wei or sub-gas live return converts to 0 wei / sub-gas wei so executeOne refuses before signing.
 */
function pegKeeperProfitWeiFromReturn(o, ethPriceUsdWad, toWei) {
  const decNum = o?.rewardDecimals !== undefined && o?.rewardDecimals !== null ? Number(o.rewardDecimals) : null;
  const hasExplicit = decNum !== null && Number.isSafeInteger(decNum) && decNum >= 0 && decNum <= 36
    && o?.rewardTokenPriceUsdWad !== undefined && o?.rewardTokenPriceUsdWad !== null && toBig(o.rewardTokenPriceUsdWad) > 0n;
  const scannedRawVal = o?.simReturnedProfitRaw ?? o?.estimatedCallerProfitRaw;
  const scannedRaw = scannedRawVal !== undefined && scannedRawVal !== null ? toBig(scannedRawVal) : 0n;
  const scannedWei = o?.grossRewardUsdWad !== undefined && o?.grossRewardUsdWad !== null ? toWei(o.grossRewardUsdWad) : 0n;
  return (ret) => {
    if (typeof ret !== "string" || !/^0x[0-9a-fA-F]{64}/.test(ret)) return null;
    const raw = BigInt(ret.slice(0, 66));
    if (raw <= 0n) return 0n;
    if (hasExplicit) {
      const usdWad = (raw * toBig(o.rewardTokenPriceUsdWad)) / (10n ** BigInt(decNum));
      return (usdWad * WAD) / ethPriceUsdWad;
    }
    if (scannedRaw > 0n && scannedWei > 0n) {
      return (raw * scannedWei) / scannedRaw;
    }
    return null;
  };
}

/**
 * Owner-configured Clipper.take entries: [{ clipper, auctionId, amt, max, who, data, minProfitDaiWad }]. W65: every
 * `who` (the exchange callee that receives the collateral) must be on the owner list KEEPER_SKY_TAKE_CALLEES
 * (comma-separated); an empty list refuses every take. The live session re-checks the signed calldata.
 */
export function parseSkyTakes(raw, { callees = process.env.KEEPER_SKY_TAKE_CALLEES } = {}) {
  const s = String(raw ?? "").trim();
  if (!s) return [];
  const allowed = new Set(String(callees ?? "").split(",").map((x) => lc(x.trim())).filter((x) => isValidAddress(x)));
  let rows;
  try {
    rows = JSON.parse(s);
  } catch {
    throw new LiveSignerError("CONFIG_INVALID", "KEEPER_SKY_TAKES_JSON is not valid JSON");
  }
  if (!Array.isArray(rows) || rows.length > 32) throw new LiveSignerError("CONFIG_INVALID", "KEEPER_SKY_TAKES_JSON must be an array of at most 32 entries");
  return rows.map((r, i) => {
    if (!isValidAddress(r?.clipper) || !isValidAddress(r?.who)) throw new LiveSignerError("CONFIG_INVALID", `KEEPER_SKY_TAKES_JSON[${i}] needs clipper and who addresses`);
    if (!allowed.has(lc(r.who))) throw new LiveSignerError("TAKE_CALLEE_NOT_ALLOWLISTED", `KEEPER_SKY_TAKES_JSON[${i}].who is not on KEEPER_SKY_TAKE_CALLEES`);
    const minProfitDaiWad = toBig(r.minProfitDaiWad ?? "0");
    if (minProfitDaiWad <= 0n) throw new LiveSignerError("CONFIG_INVALID", `KEEPER_SKY_TAKES_JSON[${i}].minProfitDaiWad must be > 0 (the callee's on-chain floor)`);
    // validate the calldata shape now so a bad entry never reaches the session
    encodeClipperTake({ id: r.auctionId, amt: r.amt, max: r.max, who: r.who, data: r.data ?? "0x" });
    return { clipper: lc(r.clipper), auctionId: toBig(r.auctionId), amt: toBig(r.amt), max: toBig(r.max), who: lc(r.who), data: lc(r.data ?? "0x"), minProfitDaiWad };
  });
}

/**
 * EOA plans from one cycle's `keepers` map. Only SIMULATED_READY + executable opportunities qualify; calldata is
 * re-encoded with the live beneficiary (never the scanner's placeholder address).
 */
export function buildKeeperLivePlans({ keepers, ethPriceUsdWad, beneficiary, chainId = 1, takes = [], daiPriceUsdWad = WAD }) {
  const plans = [];
  const skipped = [];
  if (typeof ethPriceUsdWad !== "bigint" || ethPriceUsdWad <= 0n) {
    return { plans, skipped: [{ reason: "NO_LIVE_ETH_USD_PRICE" }] };
  }
  if (!isValidAddress(beneficiary)) return { plans, skipped: [{ reason: "NO_BENEFICIARY" }] };
  const toWei = (usdWad) => (toBig(usdWad) * WAD) / ethPriceUsdWad;
  const ready = (o) => o && o.executable === true && o.action === "SIMULATED_READY";

  for (const o of keepers?.curve_pegkeeper_v2?.opportunities ?? []) {
    if (!ready(o)) continue;
    if (!isValidAddress(o.poolAddress)) {
      skipped.push({ id: `curve_pegkeeper_v2:${o.poolId}`, reason: "BAD_POOL_ADDRESS" });
      continue;
    }
    plans.push({
      id: `curve_pegkeeper_v2:${o.poolId}`, source: "curve_pegkeeper_v2", chainId, kind: "EOA", to: lc(o.poolAddress),
      data: encodePegKeeperUpdate({ beneficiary }), value: 0n, expectedProfitWei: toWei(o.grossRewardUsdWad),
      checkReturn: uint256Positive, profitWeiFromReturn: pegKeeperProfitWeiFromReturn(o, ethPriceUsdWad, toWei),
    });
  }
  for (const o of keepers?.sky_bark_redo?.opportunities ?? []) {
    if (!ready(o)) continue;
    if (o.keeper === "sky_dog_bark") {
      if (!isValidAddress(o.tx?.to) || !isValidAddress(o.urn)) {
        skipped.push({ id: `sky_dog_bark:${o.ilk}:${o.urn}`, reason: "BAD_BARK_TARGET" });
        continue;
      }
      plans.push({
        id: `sky_dog_bark:${o.ilk}:${lc(o.urn)}`, source: "sky_dog_bark", chainId, kind: "EOA", to: lc(o.tx.to),
        data: encodeDogBark({ ilk: o.ilkBytes32, urn: o.urn, kpr: beneficiary }), value: 0n, expectedProfitWei: toWei(o.grossRewardUsdWad),
        checkReturn: barkAuctionId,
      });
    } else if (o.keeper === "sky_clipper_redo") {
      if (!isValidAddress(o.clipperAddress)) {
        skipped.push({ id: `sky_clipper_redo:${o.auctionId}`, reason: "BAD_CLIPPER" });
        continue;
      }
      plans.push({
        id: `sky_clipper_redo:${lc(o.clipperAddress)}:${o.auctionId}`, source: "sky_clipper_redo", chainId, kind: "EOA", to: lc(o.clipperAddress),
        data: encodeClipperRedo({ id: o.auctionId, kpr: beneficiary }), value: 0n, expectedProfitWei: toWei(o.grossRewardUsdWad),
        checkReturn: emptyReturn,
      });
    }
  }
  for (const t of takes) {
    const daiUsd = typeof daiPriceUsdWad === "bigint" && daiPriceUsdWad > 0n ? daiPriceUsdWad : WAD;
    plans.push({
      id: `sky_clipper_take:${t.clipper}:${t.auctionId}`, source: "sky_clipper_take", chainId, kind: "EOA", to: t.clipper,
      data: encodeClipperTake({ id: t.auctionId, amt: t.amt, max: t.max, who: t.who, data: t.data }), value: 0n,
      expectedProfitWei: toWei((t.minProfitDaiWad * daiUsd) / WAD),
      checkReturn: emptyReturn,
    });
  }
  return { plans, skipped };
}

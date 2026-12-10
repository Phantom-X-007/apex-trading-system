/**
 * APEX W69 (Lane B) — VERIFIED Kamino Lend (klend) liquidation encoder for `sol_jito_bot`. Never signs or sends.
 *
 * `[refresh_reserve (every other obligation reserve)..., refresh_reserve(repay), refresh_reserve(withdraw), refresh_obligation,
 * liquidate_obligation_and_redeem_reserve_collateral_v2]`, built by `kamino_liquidation_feed.buildKlendLiquidationInstructions`
 * and verified three ways (see KLEND_LIQUIDATION_ENCODER_PROVENANCE):
 *   1. golden: byte-for-byte equal (program id, every account meta, data) to the official Kamino-Finance/klend
 *      `libs/klend-interface` `helpers::liquidate` built from the same committed mainnet bytes
 *      (test/fixtures/klend_liquidation_golden.v1.json, generator in test/golden/klend_interface_golden, pinned git rev);
 *   2. IDL: discriminators, account order / writability / signer flags and the 3 x u64 args equal the klend IDL shipped in
 *      @kamino-finance/klend-sdk 14.0.1 (src/idl/klend.json, sha256 pinned below);
 *   3. mainnet: `simulateTransaction` (sigVerify false, replaceRecentBlockhash) on 2 providers against a real healthy Main
 *      Market obligation fails at the liquidate instruction with Custom(6016) ObligationHealthy, i.e. every account
 *      constraint, both refreshes and the staleness checks passed (test/fixtures/klend_liquidation_mainnet_sim.v1.json).
 */
import { errText, isBlockedProtocol } from "./sol_rpc_safety.mjs";
import { KAMINO_MAIN_MARKET } from "./lending_liq_scanner.mjs";
import { KLEND_IX_DISC, KlendFeedRefusal, buildKlendLiquidationInstructions } from "./kamino_liquidation_feed.mjs";
import { KLEND_PROGRAM_ID, base58Decode, base58Encode } from "./sol_live_tx_signer.mjs";

export const LIVE_ORDER_CAPABLE = false;
const ZERO_PK = "11111111111111111111111111111111";
const BPF_UPGRADEABLE_LOADER = "BPFLoaderUpgradeab1e11111111111111111111111";

export const KLEND_LIQUIDATION_ENCODER_PROVENANCE = Object.freeze({
  status: "VERIFIED",
  klendRepo: "https://github.com/Kamino-Finance/klend",
  klendCommit: "c3258aaab68c1820fb0e34cab33d0d5e09ebf118", // "Prepare release 1.28.1 (#97)", klend-interface 0.12.0
  citations: Object.freeze({
    instruction: "programs/klend/src/lib.rs:365 liquidate_obligation_and_redeem_reserve_collateral_v2(liquidity_amount u64, min_received_liquidity_amount u64, max_allowed_ltv_override_percent u64)",
    accounts: "programs/klend/src/handlers/handler_liquidate_obligation_and_redeem_reserve_collateral.rs:290-371",
    accountMetas: "libs/klend-interface/src/instructions/liquidate.rs:43-121",
    sequence: "libs/klend-interface/src/helpers/liquidate.rs:32-98; helpers/common.rs:23-122; instructions/refresh.rs:20-35,76-93",
    closeFactor: "programs/klend/src/state/liquidation_operations.rs:22-72 (max_liquidatable_borrowed_amount), 81-140 (calculate_liquidation, RepayTooSmallForFullLiquidation)",
    priority: "programs/klend/src/state/liquidation_operations.rs:205-220; lending_operations.rs:1689,1745,1846,2259",
    minReceived: "programs/klend/src/lending_market/lending_operations.rs:2614-2685 (LiquidationRewardTooSmall)",
    permissioned: "programs/klend/src/utils/permissioning.rs:65-111",
    oracleSlots: "programs/klend/src/state/token_info.rs:103-182,234-241,271-277,309-311; utils/consts.rs:95-99 (NULL_PUBKEY = disabled)",
    staleness: "programs/klend/src/state/last_update.rs:115-126",
    redeem: "programs/klend/src/state/liquidation_operations.rs:140-143,322-373,821-845; lending_market/lending_operations.rs:2323-2333,2614-2685; state/reserve.rs:396-405,565-585",
    farms: "programs/klend/src/handlers/handler_liquidate_obligation_and_redeem_reserve_collateral.rs:48-77; handler_refresh_obligation_farms_for_reserve.rs:18-50",
  }),
  // The farm CPI (refresh_farms) runs only AFTER a successful liquidation (V2 handler :54-75); the healthy-obligation mainnet
  // proof returns 6016 before it, so the farm accounts are verified offline only (golden addresses / flags).
  unverified: Object.freeze(["farm refresh CPI after a successful liquidation (refresh_obligation_farms_for_reserve)"]),
  idl: Object.freeze({ package: "@kamino-finance/klend-sdk@14.0.1", file: "src/idl/klend.json", version: "1.25.0", sha256: "8227dbd383940cb42f93cee9623f2127192b988f75aa5cb8dbc477b938930c62" }),
  programId: KLEND_PROGRAM_ID,
});

/** klend `LendingError` codes (Anchor 6000 + index; libs/klend-interface/src/errors.rs at the pinned commit). */
export const KLEND_ERRORS = Object.freeze({
  6003: "InvalidAmount", 6008: "InsufficientLiquidity", 6009: "ReserveStale", 6015: "LiquidationTooSmall", 6016: "ObligationHealthy", 6017: "ObligationStale",
  6029: "InvalidOracleConfig", 6054: "InvalidPythPriceAccount", 6055: "InvalidSwitchboardAccount", 6056: "InvalidScopePriceAccount",
  6066: "LiquidationRewardTooSmall", 6087: "CollateralNonLiquidatable", 6099: "LiquidationBorrowFactorPriority",
  6100: "LiquidationLowestLiquidationLtvPriority", 6121: "RepayTooSmallForFullLiquidation", 6183: "MissingPermissioner",
});

const refuse = (code, detail) => {
  throw new KlendFeedRefusal(code, detail);
};

/**
 * Read-only proof that `KLend2g3...` is the deployed upgradeable program: `{ executable: true, owner: BPFLoaderUpgradeable,
 * data: UpgradeableLoaderState::Program { programdata } }` (4-byte tag 2 + 32-byte programdata address). Returns that address.
 */
export function verifyKlendProgramAccount(acc) {
  if (!acc || acc.executable !== true || acc.owner !== BPF_UPGRADEABLE_LOADER) refuse("PROGRAM_ACCOUNT_INVALID", "not an executable upgradeable program");
  const b = Buffer.isBuffer(acc.data) ? acc.data : Buffer.alloc(0);
  if (b.length !== 36 || b.readUInt32LE(0) !== 2) refuse("PROGRAM_ACCOUNT_INVALID", "not UpgradeableLoaderState::Program");
  return { programDataAddress: base58Encode(b.subarray(4, 36)) };
}

/**
 * Verified encoder entry point. Same inputs as `buildKlendLiquidationInstructions` plus the decoded `market`, which must be
 * Kamino Main Market's and non-permissioned. Returns `{ instructions, liquidateIndex, provenance }`.
 *
 * A withdraw reserve with a collateral farm or a repay reserve with a debt farm is refused (FARM_PATH_UNVERIFIED): the
 * farm-state validation only runs after a successful liquidation, which no read-only proof has reached yet.
 * `simulationOnlyAllowUnverifiedFarms: true` is for golden-byte tests and the read-only mainnet simulation only; nothing
 * that signs or sends may pass it.
 */
export function encodeVerifiedKlendLiquidation({ market, simulationOnlyAllowUnverifiedFarms = false, ...args }) {
  if (!market || typeof market !== "object") refuse("MARKET_FIELD_MISSING", "decoded lending market required");
  if (market.permissioningAuthority !== ZERO_PK) refuse("PERMISSIONED_MARKET", String(market.permissioningAuthority));
  if (market.emergencyMode !== 0) refuse("MARKET_EMERGENCY_MODE");
  for (const k of [args.liquidator, args.obligationAddress, args.repayReserve, args.withdrawReserve]) {
    if (isBlockedProtocol(k)) refuse("BLOCKED_PROTOCOL_DRIFT");
    try {
      if (base58Decode(String(k)).length !== 32) throw new Error("length");
    } catch (err) {
      refuse("INVALID_PUBKEY", errText(err, 40));
    }
  }
  if (simulationOnlyAllowUnverifiedFarms !== true) {
    const wd = args.reserves?.get?.(args.withdrawReserve);
    const rp = args.reserves?.get?.(args.repayReserve);
    if (!wd || !rp) refuse("RESERVE_MISSING");
    if (wd.farmCollateral !== ZERO_PK || rp.farmDebt !== ZERO_PK) refuse("FARM_PATH_UNVERIFIED", wd.farmCollateral !== ZERO_PK ? "collateral farm" : "debt farm");
  }
  const instructions = buildKlendLiquidationInstructions(args);
  const liquidateIndex = instructions.length - 1;
  const last = instructions[liquidateIndex];
  if (last.programId !== KLEND_PROGRAM_ID || !Buffer.from(last.data).subarray(0, 8).equals(KLEND_IX_DISC.liquidateV2)) refuse("ENCODER_INVARIANT", "last ix");
  if (instructions.some((ix) => ix.keys.some((k) => k.pubkey === KAMINO_MAIN_MARKET && k.isWritable))) refuse("ENCODER_INVARIANT", "market writable");
  return { instructions, liquidateIndex, provenance: KLEND_LIQUIDATION_ENCODER_PROVENANCE };
}

/**
 * Classifies a `simulateTransaction` value of a plan whose liquidate instruction sits at `liquidateIndex`:
 * `{ ok: true }` (err null), `{ ok: false, atLiquidate, code, name }` for a klend Custom error, or `{ ok: false, raw }`.
 */
export function klendSimulationVerdict(value, liquidateIndex) {
  if (!value || typeof value !== "object") return { ok: false, raw: "MALFORMED" };
  if (value.err === null) return { ok: true, unitsConsumed: value.unitsConsumed ?? null };
  const ie = value.err?.InstructionError;
  const custom = Array.isArray(ie) && ie[1] && typeof ie[1] === "object" ? ie[1].Custom : undefined;
  if (Number.isInteger(custom)) return { ok: false, index: ie[0], atLiquidate: ie[0] === liquidateIndex, code: custom, name: KLEND_ERRORS[custom] ?? null };
  return { ok: false, raw: errText(JSON.stringify(value.err), 200) };
}

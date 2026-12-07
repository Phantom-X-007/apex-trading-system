/**
 * W69 status truth (Lane B): the ONE mode vocabulary every EVM bot writes into its keeper_status.json.
 *
 * keepers_evm defined it first (mode / liveBroadcastCapable / liveArmedFlag); evm_hidden_edges_bot, oracle_rebase_bot,
 * stablecoin_depeg_bot and univ4_fluid_bot now write the same three fields with the same values, so the operator and
 * apex/app/kill_status.py (which reads `mode`: LIVE_ARMED* = armed, DRY_RUN* = disarmed) see the effective mode:
 * an open armed live session reports armed, anything else reports disarmed. Status only: nothing here arms, signs or
 * sends, and no send path reads these fields.
 */

export const EVM_STATUS_MODE_ARMED = "LIVE_ARMED_EOA_SIGNER";
export const EVM_STATUS_MODE_DISARMED = "DRY_RUN_SIMULATION_ONLY";

/**
 * @param {object|null} live the open armed live session (truthy) or null/undefined (disarmed)
 * @param {{ disarmedBroadcastCapable?: boolean, disarmedLiveArmedFlag?: boolean }} [opts] the disarmed plane's own
 *   constants (strictly false in every shipped package)
 */
export function evmStatusModeFields(live, { disarmedBroadcastCapable = false, disarmedLiveArmedFlag = false } = {}) {
  const armed = Boolean(live);
  return {
    mode: armed ? EVM_STATUS_MODE_ARMED : EVM_STATUS_MODE_DISARMED,
    liveBroadcastCapable: armed ? true : disarmedBroadcastCapable === true,
    liveArmedFlag: armed ? true : disarmedLiveArmedFlag === true,
  };
}

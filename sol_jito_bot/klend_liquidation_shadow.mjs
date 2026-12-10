/**
 * APEX W69 (Lane B) — DISARMED-only shadow simulation of one Kamino liquidation leg for the runner's status. Never signs or
 * sends: `[3 x ATA create-idempotent, ...verified encoder]` is simulated read-only (sigVerify false, replaceRecentBlockhash)
 * with the obligation's own owner as the simulated fee payer / liquidator (a disarmed process holds no key; a self-liquidation
 * reaches the same klend checks). Verdicts: HEALTHY_AT_SIM (Custom 6016 at the liquidate ix: the feed's row was stale),
 * PASSED_HEALTH_CHECK (failed later inside liquidate on a non-klend error, i.e. the simulated payer holds no debt tokens),
 * KLEND_<name> for any other klend error, or SIM_ERROR.
 */
import { encodeVerifiedKlendLiquidation, klendSimulationVerdict } from "./klend_liquidation_encoder.mjs";
import { createAtaIdempotentIx } from "./sol_live_executor.mjs";
import { SPL_TOKEN_PROGRAM_ID, compileV0Message, encodeShortVec, serializeV0Message } from "./sol_live_tx_signer.mjs";
import { errText } from "./sol_rpc_safety.mjs";

export const LIVE_ORDER_CAPABLE = false;
const ZERO_PK = "11111111111111111111111111111111";

export async function simulateKlendLiquidationLeg({ feed, rpc, row, headSlot = null }) {
  const L = row?.kaminoLiquidation;
  if (!L || typeof feed?.readObligation !== "function" || typeof rpc?.simulateTransaction !== "function") return { verdict: "NOT_CONFIGURED" };
  try {
    const st = await feed.readObligation(L.obligation, { headSlot });
    const payer = st.obligation.owner;
    const debt = st.reserves.get(L.repayReserve);
    const coll = st.reserves.get(L.withdrawReserve);
    const enc = encodeVerifiedKlendLiquidation({ market: st.market, liquidator: payer, obligationAddress: L.obligation, obligation: st.obligation, reserves: st.reserves,
      repayReserve: L.repayReserve, withdrawReserve: L.withdrawReserve, liquidityAmount: L.liquidityAmount, minReceivedLiquidityAmount: 0n });
    const setup = [
      createAtaIdempotentIx({ payer, mint: debt.mint, tokenProgram: debt.tokenProgram }),
      createAtaIdempotentIx({ payer, mint: coll.collateralMint, tokenProgram: SPL_TOKEN_PROGRAM_ID }),
      createAtaIdempotentIx({ payer, mint: coll.mint, tokenProgram: coll.tokenProgram }),
    ];
    const message = serializeV0Message(compileV0Message({ payer, instructions: [...setup, ...enc.instructions], recentBlockhash: ZERO_PK }));
    const tx = Buffer.concat([encodeShortVec(1), Buffer.alloc(64), message]).toString("base64");
    const sim = await rpc.simulateTransaction(tx, { encoding: "base64", sigVerify: false, replaceRecentBlockhash: true, commitment: "confirmed" });
    const v = klendSimulationVerdict(sim?.value, setup.length + enc.liquidateIndex);
    const verdict = v.ok ? "SIM_OK" : v.code === 6016 && v.atLiquidate ? "HEALTHY_AT_SIM" : v.atLiquidate && v.code < 6000 ? "PASSED_HEALTH_CHECK" : v.name ? `KLEND_${v.name}` : "SIM_ERROR";
    return { verdict, obligation: L.obligation, slot: String(st.slot), liquidityAmount: String(L.liquidityAmount), code: v.code ?? null, unitsConsumed: sim?.value?.unitsConsumed ?? null, ...(v.raw ? { detail: v.raw } : {}) };
  } catch (err) {
    return { verdict: "REFUSED", obligation: L.obligation, reason: err?.code ?? "ERROR", detail: errText(err, 120) };
  }
}

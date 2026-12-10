/**
 * Regenerates test/fixtures/klend_fixed_point_golden.v1.json (test-only, offline; needs cargo):
 *   node sol_jito_bot/test/golden/klend_fixed_point_ref/gen_fixture.mjs
 * Seeded cases (test/helpers/klend_fixed_cases.mjs) -> the JS evaluator picks reserves + liquidity_amount -> the Rust reference
 * (klend c3258aaa arithmetic on fixed 1.23.1) computes klend's outcome for that exact instruction, plus one random-ask vector
 * per liquidatable case. The fixture stores the Rust outputs only; the unit test re-runs the JS side against them.
 * Round 4 appends (after the 161 round-3 vectors, which stay byte-identical) Codex's two same-reserve cases and N_SAME seeded
 * same-reserve cases (`sameReserveCase`, seed SEED_SAME): the Rust reference applies ReserveLiquidity::repay before redeeming.
 */
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { evaluateKlendObligation } from "../../../kamino_liquidation_feed.mjs";
import { CODEX_R2_CASE, CODEX_R4_217_CASE, CODEX_R4_ILLIQUID_CASE, accruedSf, borrowReserveKey, decodedWorld, depositKey, genCase, rng, rustInput, sameReserveCase } from "../../helpers/klend_fixed_cases.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
export const SEED = 0x844_0003n;
export const N_RANDOM = 160;
export const SEED_SAME = 0x844_0004n;
export const N_SAME = 120;

export function evaluatorVerdict(c) {
  const w = decodedWorld(c);
  try {
    const row = evaluateKlendObligation({ address: "golden", ...w, clockUnixTs: 1_000n, obligationSlot: 1n, reserveSlot: 1n });
    if (!row.liquidatable) return { kind: "healthy", reason: row.reason };
    const L = row.kaminoLiquidation;
    const wi = c.deposits.findIndex((_, i) => depositKey(i) === L.withdrawReserve);
    const ri = c.borrows.findIndex((_, i) => borrowReserveKey(c, i) === L.repayReserve);
    return { kind: "row", withdrawIdx: wi, repayIdx: ri, ask: L.liquidityAmount.toString() };
  } catch (e) {
    if (!e.code) throw e;
    return { kind: "refused", code: e.code };
  }
}

function main() {
  const r = rng(SEED);
  const cases = [CODEX_R2_CASE, ...Array.from({ length: N_RANDOM }, (_, i) => genCase(r, `r${i}`))];
  const rs = rng(SEED_SAME);
  const sameCases = [CODEX_R4_ILLIQUID_CASE, CODEX_R4_217_CASE, ...Array.from({ length: N_SAME }, (_, i) => sameReserveCase(rs, `s${i}`))];
  const inputs = [];
  const plan = [...cases.map((c) => [c, r]), ...sameCases.map((c) => [c, rs])].map(([c, r]) => {
    const ev = evaluatorVerdict(c);
    const v = { case: c, evaluator: ev };
    if (ev.kind === "row") v.evalRef = inputs.push(rustInput(c, ev.withdrawIdx, ev.repayIdx, ev.ask)) - 1;
    if (ev.kind !== "healthy") {
      const wi = r.int(0, c.deposits.length - 1);
      const ri = r.int(0, c.borrows.length - 1);
      const ask = r.big(1n, ((accruedSf(c.borrows[ri]) + (1n << 60n) - 1n) >> 60n) + 2n);
      v.randomAsk = { withdrawIdx: wi, repayIdx: ri, ask: ask.toString() };
      v.randRef = inputs.push(rustInput(c, wi, ri, ask)) - 1;
    }
    v.healthRef = inputs.push(rustInput(c, 0, 0, 1n)) - 1;
    return v;
  });
  const target = process.env.CARGO_TARGET_DIR || path.join(os.tmpdir(), "klend_fixed_point_ref_target");
  const out = JSON.parse(execFileSync("cargo", ["run", "-q", "--release", "--manifest-path", path.join(HERE, "Cargo.toml")],
    { input: JSON.stringify(inputs), env: { ...process.env, CARGO_TARGET_DIR: target }, maxBuffer: 1 << 28 }).toString());
  const vectors = plan.map(({ evalRef, randRef, healthRef, ...v }) => ({ ...v, health: { healthy: out[healthRef].healthy, badDebt: out[healthRef].badDebt ?? false },
    ...(evalRef !== undefined ? { evalExpected: out[evalRef] } : {}), ...(randRef !== undefined ? { randomAsk: { ...v.randomAsk, expected: out[randRef] } } : {}) }));
  const fixture = {
    schema: "apex.klend_fixed_point_golden.v1",
    klend: { repo: "Kamino-Finance/klend", rev: "c3258aaab68c1820fb0e34cab33d0d5e09ebf118", release: "1.28.1" },
    crates: { fixed: "1.23.1", "fixed-macro": "1.2.0", uint: "0.9.5" },
    generator: "sol_jito_bot/test/golden/klend_fixed_point_ref (cargo run --release, input = test/helpers/klend_fixed_cases.mjs seed)",
    seed: SEED.toString(), nRandom: N_RANDOM, seedSameReserve: SEED_SAME.toString(), nSameReserve: N_SAME, vectors,
  };
  const dest = path.join(HERE, "../../fixtures/klend_fixed_point_golden.v1.json");
  fs.writeFileSync(dest, `${JSON.stringify(fixture, null, 0).replace(/\{"case"/g, '\n{"case"')}\n`);
  const kinds = vectors.reduce((m, v) => ((m[v.evaluator.kind === "refused" ? v.evaluator.code : v.evaluator.kind] = (m[v.evaluator.kind === "refused" ? v.evaluator.code : v.evaluator.kind] ?? 0) + 1), m), {});
  console.log(JSON.stringify({ dest, vectors: vectors.length, kinds }));
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) main();

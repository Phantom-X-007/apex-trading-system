#!/usr/bin/env node
/**
 * W69 live-input attack matrix: print the matrix a test run OBSERVED (not a test file).
 *
 *   APEX_ATTACK_MATRIX_OUT=<dir> node --test "<bot>/test/unit/w69_live_input_attack_matrix.test.mjs"   (once per bot)
 *   node tests/node/live_input_attack_matrix_report.mjs <dir> [--cells] [--issues]
 *
 * Each bot's run writes <dir>/<bot>.json (tests/node/live_input_attack_sim.mjs, defineAttackMatrix). This script turns
 * those records into the Markdown table of the PR body: rows = readers, columns = attack classes, every cell the label
 * the run produced (the refusal code the reader actually gave). Read-only; no network.
 */
import fs from "node:fs";
import path from "node:path";

import { ATTACK_IDS, ATTACKS } from "./live_input_attack_sim.mjs";

const args = process.argv.slice(2);
const dir = args.find((a) => !a.startsWith("--"));
if (!dir) {
  process.stderr.write("usage: live_input_attack_matrix_report.mjs <dir with <bot>.json records> [--cells] [--issues]\n");
  process.exit(2);
}
const records = fs.readdirSync(dir).filter((f) => f.endsWith(".json")).sort().map((f) => JSON.parse(fs.readFileSync(path.join(dir, f), "utf8")));
const esc = (s) => String(s).replace(/\|/g, "\\|").replace(/\s+/g, " ");
const short = (cell) => {
  if (!cell) return "MISSING";
  const tag = cell.notRun ? " (not run)" : "";
  if (cell.kind === "REFUSED") return `REFUSED(${esc(cell.observed?.code ?? cell.label.slice(8, -1))})${tag}`;
  if (cell.kind === "ACCEPTED") return `**ACCEPTED**${tag}`;
  return esc(cell.label);
};

const totals = { readers: 0, cells: 0, REFUSED: 0, "N/A": 0, ACCEPTED: 0, UNTESTABLE: 0, notRun: 0 };
const out = [];
out.push("Columns: " + ATTACK_IDS.map((id, i) => `**${i + 1}** ${id} (${ATTACKS[id].from.join(", ")})`).join(" · "), "");
for (const rec of records) {
  out.push(`### ${rec.bot}`, "", `| reader | ${ATTACK_IDS.map((_, i) => i + 1).join(" | ")} |`, `|---|${ATTACK_IDS.map(() => "---").join("|")}|`);
  for (const r of rec.readers) {
    totals.readers += 1;
    for (const id of ATTACK_IDS) {
      const c = r.cells[id];
      if (!c) continue;
      totals.cells += 1;
      totals[c.kind] += 1;
      if (c.notRun) totals.notRun += 1;
    }
    const kind = (id) => { const c = r.cells[id]; return !c ? "?" : c.kind === "REFUSED" ? "R" : c.kind === "ACCEPTED" ? "**A**" : c.kind === "N/A" ? "–" : "U"; };
    out.push(`| \`${esc(r.id)}\`${r.pending ? ` (PR ${r.pending.pr})` : ""} | ${ATTACK_IDS.map((id) => (args.includes("--cells") ? short(r.cells[id]) : kind(id))).join(" | ")} |`);
  }
  out.push("");
}
if (args.includes("--issues")) {
  out.push("### ACCEPTED cells (counterexamples)", "");
  for (const rec of records) for (const r of rec.readers) for (const id of ATTACK_IDS) {
    const c = r.cells[id];
    if (c?.kind === "ACCEPTED") out.push(`- \`${r.id}\` × ${id}${c.notRun ? ` (${c.notRun})` : ""}: ${c.issue}${c.observed?.crossed ? ` Observed: ${c.observed.crossed}` : ""}`);
  }
  out.push("");
}
out.push(`Totals: ${totals.readers} readers × ${ATTACK_IDS.length} attack classes = ${totals.cells} cells: ${totals.REFUSED} REFUSED, ${totals["N/A"]} N/A, ${totals.ACCEPTED} ACCEPTED, ${totals.UNTESTABLE} UNTESTABLE${totals.notRun ? ` (${totals.notRun} cells defined but not run on this base)` : ""}.`);
process.stdout.write(`${out.join("\n")}\n`);
